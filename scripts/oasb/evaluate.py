"""Execute strategies, isolate failing clauses, and bind delivery to fresh evidence."""
import json
import math
import os
import re
import tempfile
from pathlib import Path

from .api import PULLED_VIEWS, Error, check_translation, normalize_query, normalize_warnings, now
from . import capture, prisma
from .records import (DEVELOPMENT, PROTECTED, discovered_ids, exposed_holdouts, exposure, independence,
                      interval_text, summary, wilson)
from .store import digest, write
from .strategy import (BARE_WORD, HYPHEN_PHRASE, assign, check, core, excluded, expected_leaves, expected_tokens, failing,
                       oql, parse_combine, pulled_view, spaced_phrase, term_text, tree_ids)

MAX_CACHE = 300
LARGE_RESULT = 10_000
USD_PER_CREDIT = 0.0001


def full_eval_queries(strategy):
    """Unique OQL strings a full uncached evaluation executes (used by delivery_estimate)."""
    blocks, excludes = core(strategy), excluded(strategy)
    limits = strategy.get("limits", {})
    corpus = strategy.get("corpus", "core")
    tree = parse_combine(strategy["combine"], [b["id"] for b in blocks]) if "combine" in strategy else None
    queries = [oql(blocks, limits, corpus, excludes, tree)]
    queries += [oql([b], None, corpus) for b in [*blocks, *excludes]]
    queries += [oql([], {k: limits[k]}, corpus) for k in limits]
    if tree is None and len(blocks) > 1:
        queries += [oql([x for x in blocks if x != b], limits, corpus, excludes) for b in blocks]
    elif tree is not None:
        for b in blocks:
            for value in (True, False):
                rest = assign(tree, b["id"], value)
                if rest not in (True, False):
                    use = [x for x in blocks if x["id"] in tree_ids(rest)]
                    queries.append(oql(use, limits, corpus, excludes, rest))
    queries += [oql(blocks, limits, corpus, [x for x in excludes if x != b], tree) for b in excludes]
    for b in strategy["blocks"]:
        if b["role"] == "optional":
            comb = None if tree is None else ("and", [tree, b["id"]])
            queries.append(oql([*blocks, b], limits, corpus, excludes, comb))
    return list(dict.fromkeys(queries))


def delivery_estimate(strategy, records, abstract_stats=False):
    """Estimated credits and USD for `report` (which re-executes a full uncached evaluation)."""
    queries = full_eval_queries(strategy)
    n_ids = sum(1 for v in records.values() if v.get("work"))
    batches = math.ceil(n_ids / 100) if n_ids else 0
    credits = batches   # api.pulled(ids): 1 credit per 100 IDs
    for q in queries:
        per_call = 10 if " has (" in q else 1
        credits += per_call * (1 + batches)
    final_q = queries[0]
    credits += 10 if " has (" in final_q else 1   # opposite include_pulled count
    if abstract_stats:
        credits += (1 + len(core(strategy))) * 10
    return {"unique_queries": len(queries), "estimated_credits": credits,
            "estimated_usd": round(credits * USD_PER_CREDIT, 4),
            "note": "Reserve at least this budget for report, which re-executes a full uncached evaluation."}


def compute_term_impact(run, start_hash, strategy, final, dev_hits, measure):
    """Marginal records and development hits uniquely contributed by each term in multi-term search blocks."""
    blocks, excludes = core(strategy), excluded(strategy)
    limits = strategy.get("limits", {})
    tree = parse_combine(strategy["combine"], [b["id"] for b in blocks]) if "combine" in strategy else None
    rows = []
    for block in blocks:
        terms = block.get("terms") or []
        if len(terms) < 2:
            continue   # a 1-term block is already covered by without/<block>
        for idx, term in enumerate(terms):
            mod = [dict(b, terms=[t for i, t in enumerate(terms) if i != idx]) if b["id"] == block["id"] else b
                   for b in blocks]
            rem = measure(mod, limits, excludes, tree)
            only = max(final["count"] - rem["count"], 0)
            dev_only = sorted(dev_hits - set(rem["hits"]))
            rows.append({"block": block["id"], "term": term_text(term), "without_count": rem["count"],
                         "records_only_here": only,
                         "share_pct": round(100 * only / final["count"], 1) if final["count"] else 0.0,
                         "development_only_here": dev_only})
    rows.sort(key=lambda r: (-r["records_only_here"], r["block"], r["term"]))
    suspects = [r for r in rows if r["records_only_here"] > 0 and not r["development_only_here"]]
    reading = (
        "No term adds unique records without also being the sole route to a development work."
        if not suspects else
        f"{len(suspects)} term(s) add unique records while being the sole route to 0 development works "
        "(marginal losses can overlap across blocks). Treat these as candidates to "
        "inspect, not automatic cuts: keep terms that directly name an eligible protocol concept, tighten broad "
        "single words into phrases or proximity, and check dropped records with `sample --removed`."
    )
    out = {"at": now(), "input_hash": start_hash, "final_count": final["count"],
           "terms": rows, "suspect_count": len(suspects), "reading": reading}
    run.snapshot("term-impact", out)
    return {k: out[k] for k in ("final_count", "terms", "suspect_count", "reading")}


def evaluate(run, api, abstract_stats=False, quick=False, term_impact=False, use_cache=True):
    run.approved()
    strategy, records = run.get("strategy"), run.current_records()
    start_hash = run.fingerprint()
    check(strategy)
    blocks, excludes = core(strategy), excluded(strategy)
    limits = strategy.get("limits", {})
    corpus = strategy.get("corpus", "core")
    tree = parse_combine(strategy["combine"], [b["id"] for b in blocks]) if "combine" in strategy else None
    ids = {k for k, v in records.items() if v["work"]}
    view = pulled_view(strategy)
    api.include_pulled = PULLED_VIEWS[view]
    # Pulled status changes nightly, so ask OpenAlex now rather than trusting stored records.
    pulled_known = api.pulled(ids)
    cache = {}
    cache_path = run.root / "query-cache.json"
    persisted = {}
    if cache_path.is_file():
        try:
            persisted = json.loads(cache_path.read_text(encoding="utf-8")).get("entries") or {}
        except (OSError, json.JSONDecodeError):
            persisted = {}
    cache_stats = {"reused_lines": 0, "queried_lines": 0}

    def measure(use=(), lims=None, ex=(), combine=None, *, paired=False, refresh=False):
        query = oql(list(use), lims, corpus, list(ex), combine)
        if not refresh and query in cache:
            return cache[query]
        ckey = digest({"version": 2, "query": query, "include_pulled": api.include_pulled, "pulled_known": sorted(pulled_known)})
        entry = persisted.get(ckey)
        if use_cache and not refresh and entry and (not paired or "opposite_count" in entry):
            unchecked = ids - set(entry.get("checked_ids") or [])
            extra = api.members(entry["oqo"], unchecked) if (entry["count"] and unchecked) else set()
            known_hits = (set(entry["hits"]) | extra) & ids
            if len(known_hits) <= entry["count"]:
                persisted[ckey] = dict(entry, at=now(), hits=sorted(set(entry["hits"]) | extra),
                                       checked_ids=sorted(set(entry.get("checked_ids") or []) | ids))
                cache_stats["reused_lines"] += 1
                cache[query] = {"oql": entry["oql"], "oqo": entry["oqo"], "count": entry["count"],
                                "hits": sorted(known_hits), "warnings": entry.get("warnings", [])}
                if paired:
                    return cache[query], entry["opposite_count"]
                return cache[query]
        parsed = api.validate(query)
        check_translation(parsed["oqo"], corpus, expected_leaves(use, lims, ex, combine),
                          expected_tokens(use, lims, ex, combine))
        result = api.run(parsed["oql"])
        if normalize_query(result["oqo"]) != normalize_query(parsed["oqo"]):
            raise Error("The executed query differs from the validated query object.")
        hits = api.members(result["oqo"], ids) if result["count"] else set()
        if len(hits) > result["count"]:
            raise Error("Known-work matches exceed the total. Rerun the evaluation.")
        warnings = parsed["validation"].get("warnings", [])
        persisted[ckey] = {"at": now(), "oql": result["oql"], "oqo": result["oqo"], "count": result["count"],
                           "hits": sorted(hits), "checked_ids": sorted(ids), "warnings": warnings}
        cache_stats["queried_lines"] += 1
        cache[query] = {"oql": result["oql"], "oqo": result["oqo"], "count": result["count"],
                        "hits": sorted(hits), "warnings": warnings}
        if paired:
            other = api.run(result["oql"], include_pulled=not api.include_pulled)
            if normalize_query(other["oqo"]) != normalize_query(result["oqo"]):
                raise Error("OpenAlex changed the query when checking the opposite pulled view.")
            persisted[ckey]["opposite_count"] = other["count"]
            return cache[query], other["count"]
        return cache[query]

    # Both counts belong to one cache entry and are refreshed as a pair.
    for refresh in (False, True):
        final, other = measure(blocks, limits, excludes, tree, paired=True, refresh=refresh)
        matching = other - final["count"] if view == "exclude" else final["count"] - other
        if matching >= 0:
            break
    else:
        raise Error("OpenAlex returned inconsistent pulled counts twice. Retry eval --no-cache later.")
    hits = set(final["hits"])
    lines = {}
    for b in blocks:
        lines["block/" + b["id"]] = measure([b])
    for b in excludes:
        lines["exclude/" + b["id"]] = measure([b])
    for key in limits:
        lines["limit/" + key] = measure((), {key: limits[key]})
    notes = []
    # --quick skips the ablation lines (without/, drop-route/, with/) to save requests during development;
    # the block, exclusion and limit lines stay because miss explanations depend on them.
    if not quick:
        if tree is None and len(blocks) > 1:
            for b in blocks:
                lines["without/" + b["id"]] = measure([x for x in blocks if x != b], limits, excludes)
        elif tree is not None:
            # without/X: X relaxed (always satisfied), what X costs. drop-route/X: X removed as an
            # entry route (never satisfied), what X adds; only meaningful for a block under an OR.
            for b in blocks:
                for prefix, value in (("without/", True), ("drop-route/", False)):
                    rest = assign(tree, b["id"], value)
                    if rest is True:
                        notes.append(f"without/{b['id']} not assessed: relaxing it leaves no search block.")
                    elif rest is not False:
                        use = [x for x in blocks if x["id"] in tree_ids(rest)]
                        lines[prefix + b["id"]] = measure(use, limits, excludes, rest)
        for b in excludes:
            lines["without/" + b["id"]] = measure(blocks, limits, [x for x in excludes if x != b], tree)
        for b in strategy["blocks"]:
            if b["role"] == "optional":
                if tree is None:
                    lines["with/" + b["id"]] = measure([*blocks, b], limits, excludes)
                else:
                    lines["with/" + b["id"]] = measure([*blocks, b], limits, excludes, ("and", [tree, b["id"]]))

    def explain(wid):
        if wid in pulled_known and view == "exclude":
            return ["pulled"]   # left out by OpenAlex's default view, whatever the blocks match
        values = {b["id"]: wid in lines["block/" + b["id"]]["hits"] for b in blocks}
        reasons = ["block/" + x for x in (failing(tree, values) if tree else [k for k, v in values.items() if not v])]
        reasons += ["exclude/" + b["id"] for b in excludes if wid in lines["exclude/" + b["id"]]["hits"]]
        reasons += [k for k in lines if k.startswith("limit/") and wid not in lines[k]["hits"]]
        return reasons

    missed = {wid: explain(wid) for wid in sorted(ids - hits)}
    if any(not reasons for reasons in missed.values()):
        raise Error("A missed work matched every required clause. Repeat against the current index.")
    if any(explain(wid) for wid in hits):
        raise Error("A retrieved work failed a required clause in its own line. Repeat against the current index.")
    if start_hash != run.fingerprint():
        raise Error("Inputs changed during evaluation. Rerun with the current files.")
    out = {"at": now(), "input_hash": start_hash, "final": final, "lines": lines, "misses": missed,
           "sets": summary(records, hits), "strategy": strategy, "corpus": corpus,
           "ablation": "not run (quick evaluation)" if quick else "assessed", "ablation_notes": notes, "quick": quick,
           "pulled": {"view": view, "include_pulled": PULLED_VIEWS[view], "final_pulled_works": matching,
                      "known_pulled": sorted(pulled_known)},
           "cache": dict(cache_stats, enabled=use_cache)}
    if term_impact:
        dev_ids = {k for k, v in records.items() if v["role"] in DEVELOPMENT and v["work"]}
        out["term_impact"] = compute_term_impact(run, start_hash, strategy, final, hits & dev_ids, measure)
    elif final["count"] > LARGE_RESULT:
        measured = (run.root / "latest-term-impact.json").is_file()
        out["large_result"] = {
            "count": final["count"], "threshold": LARGE_RESULT, "term_impact_measured": measured,
            "advice": ("Result exceeds 10,000 works. Run `eval --term-impact` once before critique to see which "
                       "individual terms add the most unique volume, tighten noisy single words into phrases or "
                       "proximity, and verify with `sample --removed`.")
        }
    if abstract_stats:
        def no_abs(line):
            total = line["count"]
            if not total:
                return {"without_abstract": 0, "total": 0, "pct_without_abstract": 0.0}
            oqo_na = dict(line["oqo"], filter_rows=[*line["oqo"].get("filter_rows", []),
                                                    {"column_id": "has_abstract", "value": False}])
            n = api.run(oqo_na)["count"]
            return {"without_abstract": n, "total": total, "pct_without_abstract": round(100 * n / total, 1)}
        stats = {"final": no_abs(final),
                 "blocks": {k: no_abs(lines[k]) for k in lines if k.startswith("block/")}}
        block_pcts = [v["pct_without_abstract"] for v in stats["blocks"].values() if v["total"]]
        if block_pcts and stats["final"]["total"] and stats["final"]["pct_without_abstract"] < min(block_pcts):
            stats["attrition_note"] = (
                f"Final query has {stats['final']['pct_without_abstract']}% works without abstracts vs "
                f"{min(block_pcts)}%-{max(block_pcts)}% in individual blocks; ANDing text blocks is "
                "disproportionately dropping abstract-less records. Consider `rescue` or a no-abstract fallback branch."
            )
        out["abstract_stats"] = stats
    decisions = run.current_screening()
    out["screening"] = decisions
    out["screened_batches"] = run.screened_batches(decisions)
    out["precision"] = precision(run, final["oqo"], final["count"])
    notice = run.eligibility_notice()
    if notice:
        out["eligibility_notice"] = notice
    if decisions:
        protected = {k for k, r in run.get("records").items() if r["role"] in PROTECTED}
        irrel_ids = sorted({e["work_id"] for e in decisions.values() if e["decision"] == "exclude"}
                           - set(records) - protected)
        if irrel_ids:
            irrel_hits = sorted(api.members(final["oqo"], set(irrel_ids))) if final["count"] else []
            out["irrelevant"] = {
                "screened_excluded": len(irrel_ids),
                "matched": len(irrel_hits),
                "match_rate": round(len(irrel_hits) / len(irrel_ids), 4),
                "hits": irrel_hits,
            }
    if start_hash != run.fingerprint():
        raise Error("Inputs changed during evaluation. Rerun with the current files.")
    trimmed = dict(sorted(persisted.items(), key=lambda kv: kv[1].get("at", ""))[-MAX_CACHE:])
    write(cache_path, {"updated_at": now(), "entries": trimmed})
    out["independence"] = independence(run, records)
    out["delivery_estimate"] = delivery_estimate(strategy, records, abstract_stats=abstract_stats)
    out["usage"] = {"credits_reported": api.credits, "usd_reported": round(api.cost_usd, 6),
                    "responses_without_cost_header": api.unpriced}
    return out


STEM_RATIO, STEM_MIN = 3, 100        # stemmed count at least 3x the exact word and 100 more works
PHRASE_RATIO, PHRASE_MIN = 1.5, 50   # quoted hyphenated term at least 1.5x its phrase and 50 more works


def term_counts(run, api, block_id=None):
    """Per-term counts that expose stemming collisions and hyphenated terms that are not phrases.

    For a bare word, compares the stemmed count with the exact word: "fasting" stems to "fast"
    (2026-11-25: 471,555 titles stemmed vs 33,935 exact). For a quoted hyphenated term, compares
    it with its spaced phrase: "open-field" runs as open AND field (10,487 vs 4,872)."""
    strategy = run.get("strategy")
    check(strategy)
    corpus, limits = strategy.get("corpus", "core"), strategy.get("limits", {})
    api.include_pulled = PULLED_VIEWS[pulled_view(strategy)]
    blocks = [b for b in strategy["blocks"] if b["role"] != "screen" and b.get("terms")]
    if block_id is not None:
        blocks = [b for b in blocks if b["id"] == block_id]
        if not blocks:
            raise Error(f"No block with terms has the ID {block_id!r}.")
    cache = {}

    def count(block, term):
        probe = {"id": "term", "role": "search", "field": block.get("field", "title-abstract"), "terms": [term], "rationale": ""}
        query = oql([probe], limits, corpus)
        if query not in cache:
            parsed = api.validate(query)
            check_translation(parsed["oqo"], corpus, expected_leaves([probe], limits), expected_tokens([probe], limits))
            cache[query] = api.run(parsed["oql"])["count"]
        return cache[query]

    rows, flags = [], []
    for b in blocks:
        for t in b["terms"]:
            row = {"block": b["id"], "term": term_text(t), "count": count(b, t)}
            if isinstance(t, str) and BARE_WORD.fullmatch(t):
                exact = count(b, f'"{t}"')
                row["exact_count"] = exact
                if row["count"] >= STEM_RATIO * max(exact, 1) and row["count"] - exact >= STEM_MIN:
                    row["flag"] = "stemming_expands"
                    row["message"] = (f"Stemmed {t} matches {row['count']:,} works but the exact word only {exact:,}: its stem "
                                      f"also matches other words. Consider \"{t}\" or listing the variants you want.")
            elif isinstance(t, str) and HYPHEN_PHRASE.fullmatch(t):
                phrase = count(b, spaced_phrase(t))
                row["phrase_count"] = phrase
                if row["count"] >= PHRASE_RATIO * max(phrase, 1) and row["count"] - phrase >= PHRASE_MIN:
                    row["flag"] = "hyphen_not_phrase"
                    row["message"] = (f"{t} matches {row['count']:,} works as an AND of its parts; the phrase "
                                      f"{spaced_phrase(t)} matches {phrase:,} and also covers the hyphenated spelling.")
            rows.append(row)
            if "flag" in row:
                flags.append(row)
    data = {"at": now(), "corpus": corpus, "limits": limits, "pulled": pulled_view(strategy), "terms": rows,
            "flagged": flags, "requests": len(cache),
            "usage": {"credits_reported": api.credits, "usd_reported": round(api.cost_usd, 6)},
            "note": "Each count is the term alone in its block's field, with the strategy's corpus and limits."}
    uid = run.snapshot("term-counts", data)
    return dict(data, snapshot=uid)


def reviewed_fields(result):
    def signature(line):
        return {"oqo": normalize_query(line["oqo"]), "hits": line["hits"], "count": line["count"],
                "warnings": normalize_warnings(line["warnings"])}
    return {"inputs": result["input_hash"], "final": signature(result["final"]),
            "lines": {k: signature(v) for k, v in result["lines"].items()},
            **{k: result.get(k) for k in ("pulled", "abstract_stats", "screening", "precision", "irrelevant")}}


def evidence(result):
    return digest(reviewed_fields(result))


def save_eval(run, data):
    previous = run.latest("evaluations")[1] if (run.root / "latest-evaluations.json").exists() else None
    if previous:
        new, old = set(data["final"]["hits"]), set(previous["final"]["hits"])
        checked = new | set(data["misses"])
        earlier = old | set(previous["misses"])
        data["change"] = {"previous_at": previous["at"], "count_delta": data["final"]["count"] - previous["final"]["count"],
                          "gained": sorted((new - old) & earlier), "lost": sorted((old - new) & checked),
                          "newly_checked": sorted(checked - earlier)}
    return run.snapshot("evaluations", data)


PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
NUMBER = re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?![\d,])|(?<![\d.,])\d+(?![\d,])")


BROADEN_SHARE, BROADEN_MIN = 0.20, 500   # growth that needs evidence: +20% and at least 500 more works
HIGH_COST_PER_GAIN = 5000                # records per gained development work that flags disproportionate broadening
SAMPLE_KEYS = ("sample", "seed")


def revision_cost(data, dev):
    """What the latest revision cost: the count change against development works gained and lost.
    Only development works are used, so holdout results stay hidden from the builder."""
    change = data.get("change")
    if not change:
        return None
    gained, lost = sorted(dev & set(change["gained"])), sorted(dev & set(change["lost"]))
    delta, count = change["count_delta"], data["final"]["count"]
    previous = count - delta
    per_gain = round(delta / len(gained)) if gained and delta > 0 else None
    out = {"count_delta": delta, "previous_count": previous, "development_gained": gained, "development_lost": lost,
           "works_per_gained_development_work": per_gain}
    if delta > max(BROADEN_MIN, BROADEN_SHARE * previous) and not gained:
        out["warning"] = {"code": "broadening_without_gain",
                          "message": f"The search grew by {delta:,} works ({100 * delta / max(previous, 1):.0f}%) without "
                                     "gaining a development work. Keep the broadening only if `sample --added` shows "
                                     "eligible works among the added records; otherwise revert it."}
    elif delta > max(BROADEN_MIN, BROADEN_SHARE * previous) and per_gain is not None and per_gain >= HIGH_COST_PER_GAIN:
        out["warning"] = {"code": "high_cost_broadening",
                          "message": f"The search grew by {delta:,} works ({per_gain:,} extra works per gained development "
                                     "work). Check `eval --term-impact` or tighten broad terms into phrases or proximity, "
                                     "and verify with `sample --removed`."}
    return out


def precision(run, final_oqo, count):
    """Share of eligible records in screened random samples of exactly this search, with 95% Wilson
    intervals, counting 'unclear' as ineligible (strict) and as eligible (lenient)."""
    folder = run.root / "discovery"
    screening = run.current_screening()
    scope = run.eligibility_hash()
    include_pulled = PULLED_VIEWS[pulled_view(run.get("strategy"))]
    target = normalize_query(final_oqo)
    matching, stale, unverified = set(), 0, 0
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        batch = json.loads(p.read_text(encoding="utf-8"))
        if batch.get("route") != "sample":
            continue
        if not batch.get("eligibility_hash") or type(batch.get("include_pulled")) is not bool:
            unverified += 1
            continue
        oqo = {k: v for k, v in (batch.get("oqo") or {}).items() if k not in SAMPLE_KEYS}
        if (normalize_query(oqo) != target or batch.get("eligibility_hash") != scope
                or batch.get("include_pulled") is not include_pulled):
            stale += 1
            continue
        matching.add(p.stem)
    by_id = {}
    for event in screening.values():
        if event["discovery"] in matching:
            wid, decision = event["work_id"], event["decision"]
            if by_id.setdefault(wid, decision) != decision:
                raise Error("Conflicting pilot decisions. Reconcile with screen --adjudicate.")
    decisions = list(by_id.values())
    n = len(decisions)
    stats = {"screened": n, "samples": len(matching), "samples_of_earlier_strategies": stale}
    if unverified:
        stats["unverified_samples"] = unverified
        stats["warning"] = (f"Omitted {unverified} random sample(s) missing eligibility or pulled settings. "
                            "Draw and screen a new pilot to measure current precision.")
    if not n:
        return dict(stats, note="No screened random sample of this exact search. Run `sample --from-strategy` and screen it.")
    inc, unc = decisions.count("include"), decisions.count("unclear")

    def view(eligible):
        lo, hi = wilson(eligible, n)
        return {"eligible": eligible, "precision": round(eligible / n, 4), "ci95": [lo, hi],
                "estimated_eligible_records": [round(lo * count), round(eligible / n * count), round(hi * count)]}
    return {**stats, "include": inc, "unclear": unc, "exclude": decisions.count("exclude"),
            "strict": view(inc), "lenient": view(inc + unc)}


def precision_text(p):
    if not p["screened"]:
        return p["note"]
    s, l = p["strict"], p["lenient"]
    return (f"{s['eligible']} of {p['screened']} screened records eligible: {100 * s['precision']:.0f}% "
            f"(95% CI {100 * s['ci95'][0]:.0f}–{100 * s['ci95'][1]:.0f}%), about {s['estimated_eligible_records'][1]:,} "
            f"eligible records (range {s['estimated_eligible_records'][0]:,}–{s['estimated_eligible_records'][2]:,}). "
            f"Counting {p['unclear']} unclear as eligible: {100 * l['precision']:.0f}% "
            f"({100 * l['ci95'][0]:.0f}–{100 * l['ci95'][1]:.0f}%).")


def critique_figures(uid, current):
    """Development-only figures a critique may cite as {placeholders}; review fills them in, so a
    critique cannot quote stale numbers. Holdout results are not offered to the builder."""
    figures = {"evaluation_id": uid, "evaluated_at": current["at"], "final_count": f"{current['final']['count']:,}"}
    if "pulled" in current:
        figures["pulled_count"] = f"{current['pulled']['final_pulled_works']:,}"
    found = resolved = 0
    for role in sorted(DEVELOPMENT):
        s = current["sets"][role]
        figures[f"{role}_retrieved"], figures[f"{role}_resolved"] = str(s["retrieved"]), str(s["resolved"])
        figures[f"{role}_recall"] = interval_text(s)
        found, resolved = found + s["retrieved"], resolved + s["resolved"]
    figures["development_retrieved"], figures["development_resolved"] = str(found), str(resolved)
    figures["development_recall"] = interval_text({"relative_recall": found / resolved if resolved else None,
                                                   "relative_recall_ci95": wilson(found, resolved)})
    figures["development_missed"] = str(resolved - found)
    if "abstract_stats" in current:
        figures["without_abstract_pct"] = f"{current['abstract_stats']['final']['pct_without_abstract']}%"
    else:
        figures["without_abstract_pct"] = "not measured (eval ran without --abstract-stats)"
    return figures


def earlier_counts(run, uid):
    """Final counts of the workspace's other evaluations, for catching a critique that quotes them."""
    out = set()
    for p in (run.root / "evaluations").glob("*.json"):
        if p.stem != uid:
            count = json.loads(p.read_text(encoding="utf-8"))["final"]["count"]
            if count >= 100 and not 1900 <= count <= 2100:   # skip small numbers and year-like values
                out.add(count)
    return out


def current_inputs(run, evaluation):
    """An unscreened draw can change pilot totals without changing any decision."""
    final = evaluation["final"]
    return (evaluation["input_hash"] == run.fingerprint()
            and evaluation.get("precision") == precision(run, final["oqo"], final["count"]))


def review(run, path):
    uid, current = run.latest("evaluations")
    if not current_inputs(run, current):
        raise Error("Evaluate the updated workspace before reviewing.")
    if current.get("quick"):
        raise Error("The latest evaluation was --quick and has no ablation lines. Run eval without --quick, then review.")
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    sections = ("scope", "vocabulary", "boolean_and_fields", "limits", "retrieval", "limitations")
    for section in sections:
        if not isinstance(document.get(section), str) or not document[section].strip():
            raise Error(f"The critique needs a finding and disposition for {section}.")
    if document.get("decision") != "ready":
        raise Error("Address outstanding findings, reevaluate, and submit the revised critique.")
    figures = critique_figures(uid, current)
    used, unknown = set(), set()

    def fill(match):
        name = match[1]
        if name not in figures:
            unknown.add(name)
            return match[0]
        used.add(name)
        return figures[name]
    filled = {k: PLACEHOLDER.sub(fill, v) if isinstance(v, str) else v for k, v in document.items()}
    if unknown:
        raise Error("Unknown critique placeholder(s): " + ", ".join(sorted(unknown))
                    + ". Available: " + ", ".join("{" + k + "}" for k in figures) + ".")
    cited = {int(n.replace(",", "")) for v in filled.values() if isinstance(v, str) for n in NUMBER.findall(v)}
    stale = sorted(cited & earlier_counts(run, uid))
    if stale and current["final"]["count"] not in cited:
        raise Error(f"The critique cites {', '.join(f'{n:,}' for n in stale)} works, the final count of an earlier "
                    f"evaluation, but not the current {current['final']['count']:,}. Update it, or write {{final_count}} "
                    "and let review fill in the current figure.")
    uid_review = run.snapshot("reviews", {"at": now(), "evaluation": uid, "evidence": evidence(current),
                                          "critique": filled, "template": document,
                                          "figures": {k: figures[k] for k in sorted(used)}})
    return {"review": uid_review, "evaluation": uid, "placeholders_filled": sorted(used)}


def pulled_text(p):
    if p["view"] == "exclude":
        return (f"Pulled works: excluded (request parameter include_pulled=false, OpenAlex's default view since "
                f"2026-11-19). {p['final_pulled_works']} retracted, withdrawn or removed works matching this search are "
                "left out of the count and the export.")
    return (f"Pulled works: included (request parameter include_pulled=true). {p['final_pulled_works']} of the "
            "retrieved works are retracted, withdrawn or removed; check their pull notices before screening.")


def report(run, api):
    review_id, critic = run.latest("reviews")
    _, last = run.latest("evaluations")
    if critic["evidence"] != evidence(last) or not current_inputs(run, last):
        raise Error("The critique is stale. Evaluate and review the current strategy.")
    fresh = evaluate(run, api, abstract_stats="abstract_stats" in last, use_cache=False)
    uid = save_eval(run, fresh)
    if critic["evidence"] != evidence(fresh):
        before, after = reviewed_fields(last), reviewed_fields(fresh)
        changed = ", ".join(k for k in after if after[k] != before[k])
        raise Error(f"Live validation changed the retrieval evidence ({changed}). Review the new evaluation.")
    query = fresh["final"]
    scope = run.scope_data()
    audit = ["# OpenAlex search audit", "", scope["protocol"]["question"], "",
             f"Executed {fresh['at']} via the OpenAlex OQL API. Works retrieved: {query['count']}.",
             f"Corpus: {fresh['corpus']}. Block ablation: {fresh['ablation']}"
             + ("".join(" " + n for n in fresh.get("ablation_notes", [])) or "."),
             pulled_text(fresh["pulled"]),
             "", "## Search as executed", "", "```text", query["oql"], "```", "",
             "## Scope and eligibility", "", json.dumps(scope, ensure_ascii=False, indent=2),
             "", "## Counts and known records", "", "| Line | Works | Known works retrieved |",
             "|---|---:|---:|", f"| Final | {query['count']} | {len(query['hits'])} |"]
    for name, line in fresh["lines"].items():
        audit.append(f"| {name} | {line['count']} | {len(line['hits'])} |")
    if "abstract_stats" in fresh:
        st = fresh["abstract_stats"]
        audit.extend(["", "## Missing-abstract attrition", "",
                      "| Line | Without abstract | Total | % without abstract |",
                      "|---|---:|---:|---:|",
                      f"| Final | {st['final']['without_abstract']} | {st['final']['total']} | {st['final']['pct_without_abstract']}% |"])
        for name, row in st["blocks"].items():
            audit.append(f"| {name} | {row['without_abstract']} | {row['total']} | {row['pct_without_abstract']}% |")
        if st.get("attrition_note"):
            audit.extend(["", st["attrition_note"]])
    audit.extend(["", "| Set | Eligible | Resolved | Retrieved | Relative recall (95% CI) |", "|---|---:|---:|---:|---|"])
    for role, s in fresh["sets"].items():
        audit.append(f"| {role} | {s['eligible']} | {s['resolved']} | {s['retrieved']} | {interval_text(s)} |")
    audit += ["", "Coverage uses all eligible records. Relative recall uses resolved records within each set.",
              "A set with zero resolved works supplies no recall estimate. Intervals are 95% Wilson score",
              "intervals; with only a few known works they are wide, and they describe the known works only.",
              ""]
    records = run.current_records()
    if fresh.get("eligibility_notice"):
        audit.extend([fresh["eligibility_notice"], ""])
    exposed = exposed_holdouts(run, records)
    post = None
    if exposed:
        earlier = [e for e in exposure(run) if set(e["ids"]) & set(exposed)]
        unexposed = summary({k: v for k, v in records.items() if k not in exposed}, set(query["hits"]))
        post = {"exposed": exposed, "first_exposed_at": min(e["at"] for e in earlier),
                "earlier_reports": sorted({e["report"] for e in earlier}),
                "unexposed_sets": {role: unexposed[role] for role in PROTECTED}}
        audit += ["## Holdout exposure", "",
                  f"**Post-exposure delivery.** {len(exposed)} validation or benchmark work(s) had their retrieval "
                  f"shown in earlier report(s) {', '.join(post['earlier_reports'])} (first at {post['first_exposed_at']}). "
                  "Any revision since then may have been informed by those results, so their relative recall is no "
                  "longer an independent estimate.", "",
                  "| Set, excluding exposed works | Resolved | Retrieved | Relative recall (95% CI) |", "|---|---:|---:|---|"]
        audit += [f"| {role} | {s['resolved']} | {s['retrieved']} | {interval_text(s)} |"
                  for role, s in post["unexposed_sets"].items()]
        audit += ["", "Exposed works: " + ", ".join(exposed), ""]
    else:
        audit += ["## Holdout exposure", "", "No validation or benchmark result had been shown in an earlier delivery.", ""]
    disclosed = discovered_ids(run)
    discovered = disclosed | {wid for path in (run.root / "discovery").glob("*.json")
                              for wid in run.get("discovery/" + path.stem).get("protected_hits", [])}
    seen_holdouts = sorted(disclosed & {k for k, v in records.items() if v["role"] in PROTECTED})
    audit += ["", "## Holdout selection and blinding", "",
              "Local validation and benchmark roles are protected from intermediate CLI output and mining, "
              "not from an agent with filesystem access. A local holdout is not necessarily blinded."]
    if seen_holdouts:
        audit += ["Known holdouts previously returned in this workspace's discovery batches: "
                  + ", ".join(seen_holdouts) + ". These are not blinded to the development agent."]
    audit += ["For separate-context validation use holdout-split and holdout-score in an isolated reviewer workspace.", ""]
    prec = fresh["precision"]
    audit += ["## Precision", "", "From screened random samples of exactly this search (`sample --from-strategy`). "
              + precision_text(prec), ""]
    if prec.get("warning"):
        audit.extend([prec["warning"], ""])
    estimate = capture.capture_recapture(run)   # diagnostic: archived in validation.json, not shown in the audit
    audit += ["## Missed works", ""]
    audit += [f"- {wid} — {', '.join(reasons)}" for wid, reasons in fresh["misses"].items()] or ["No resolved known works missed."]
    audit += [f"- Unresolved ({role}) — {alias}" for role, s in fresh["sets"].items() for alias in s["unresolved"]]
    if fresh["pulled"]["known_pulled"]:
        audit += ["", "Known works OpenAlex marks as pulled: " + ", ".join(fresh["pulled"]["known_pulled"]) + "."]
    audit += ["", "## Search lines as executed", ""]
    for name, line in fresh["lines"].items():
        audit.extend([f"### {name}", "", "```text", line["oql"], "```", ""])
    # Order by each evaluation's own timestamp; file times change when a workspace is copied or cloned.
    stamped = [(json.loads(p.read_text(encoding="utf-8")), p.stat().st_mtime_ns)
               for p in (run.root / "evaluations").glob("*.json")]
    history = [item for item, _ in sorted(stamped, key=lambda x: (x[0]["at"], x[1]))]
    audit += ["## Revision history", ""]
    for item in history:
        change = item.get("change", {})
        audit.append(f"- {item['at']} — {item['final']['count']} works. "
                     f"Known works gained: {', '.join(change.get('gained', [])) or 'none'}. "
                     f"Lost: {', '.join(change.get('lost', [])) or 'none'}.")
    audit += ["", "## PRESS-structured internal critique", ""]
    audit += [f"- **{k}** — {v}" for k, v in critic["critique"].items() if k != "decision"]
    if critic.get("figures"):
        audit += ["", f"Figures in braces in the critique template were filled in by `review` from evaluation "
                      f"{critic['evaluation']}: " + "; ".join(f"`{{{k}}}` = {v}" for k, v in critic["figures"].items()) + "."]
    checklist = prisma.items(run, fresh, critic, run.get("scope")["decision"])
    audit += [""] + prisma.section(checklist)
    audit += ["", "Draft for human peer review. OpenAlex metadata and counts can change.", ""]
    target = run.root / "reports"
    target.mkdir(exist_ok=True)
    dest = target / uid
    with tempfile.TemporaryDirectory(dir=target) as tmp:
        stage = Path(tmp) / "stage"
        stage.mkdir()
        (stage / "final-query.oql").write_text(query["oql"] + "\n", encoding="utf-8")
        write(stage / "final-query.json", query["oqo"])
        write(stage / "prisma-s.json", {"guideline": prisma.CITATION, "items": checklist})
        (stage / "audit.md").write_text("\n".join(audit), encoding="utf-8")
        write(stage / "validation.json", {"evaluation_id": uid, "review_id": review_id, "evaluation": fresh,
                                          "records": records, "scope": scope, "review": critic,
                                          "history": history, "scope_approval": run.get("scope"),
                                          "screening": fresh["screening"], "disclosed_ids": sorted(disclosed),
                                          "discovery_ids": sorted(discovered), "build_usd_reported": run.logged_usd(),
                                          "post_exposure": post, "discovery_exposed_holdouts": seen_holdouts,
                                          "precision": prec, "capture_recapture": estimate})
        if not current_inputs(run, fresh):
            raise Error("Inputs changed before delivery.")
        os.replace(stage, dest)
    # This audit reveals holdout retrieval. Record it outside the input fingerprint, so the
    # delivered evidence stays valid while later deliveries are labelled post-exposure.
    shown = sorted(k for k, r in records.items() if r["role"] in PROTECTED and r["work"])
    run.put("exposure", {"events": [*exposure(run), {"at": fresh["at"], "report": uid, "ids": shown}]})
    return {"report": str(dest), "validated_at": fresh["at"], "count": query["count"],
            "post_exposure": bool(post), "exposed_holdouts": exposed}
