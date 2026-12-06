import atexit
import json
import logging
import os
import re
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from functools import lru_cache
from math import sqrt
from pathlib import Path
from typing import List, Optional

import pandas as pd
from fastapi import FastAPI, File, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from posthog import Posthog
from posthog.ai.openai import OpenAI as PostHogOpenAI
from posthog.integrations.asgi import PosthogASGIMiddleware
from pydantic_settings import BaseSettings, SettingsConfigDict

from pipeline import discover_themes, discover_secondary_themes, classify_comment, client, MODEL

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings loaded from the backend environment file."""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).with_name(".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    posthog_project_token: Optional[str] = None
    posthog_host: Optional[str] = None
    environment: str = "development"


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings for dependency-friendly access."""
    return Settings()


settings = get_settings()
_posthog_token = (settings.posthog_project_token or "").strip()
_posthog_host = (settings.posthog_host or "").strip()
posthog_client: Optional[Posthog]
posthog_log_provider: Optional[LoggerProvider] = None
posthog_logs_logger = logging.getLogger("tally.posthog.logs")
posthog_logs_logger.propagate = False

if _posthog_token and _posthog_host:
    posthog_client = Posthog(
        _posthog_token,
        host=_posthog_host,
        enable_exception_autocapture=True,
        privacy_mode=False,
    )
    atexit.register(posthog_client.shutdown)

    # Export only the purpose-written logs below, leaving existing application loggers untouched.
    posthog_log_provider = LoggerProvider()
    posthog_log_provider.add_log_record_processor(
        BatchLogRecordProcessor(
            OTLPLogExporter(
                endpoint=f"{_posthog_host.rstrip('/')}/i/v1/logs",
                headers={"Authorization": f"Bearer {_posthog_token}"},
            )
        )
    )
    posthog_log_handler = LoggingHandler(logger_provider=posthog_log_provider)
    posthog_logs_logger.addHandler(posthog_log_handler)
    posthog_logs_logger.setLevel(logging.INFO)
else:
    posthog_client = None
    if settings.environment.lower() != "production":
        missing_variable = (
            "POSTHOG_PROJECT_TOKEN" if not _posthog_token else "POSTHOG_HOST"
        )
        logger.warning(
            "%s variable required by PostHog is missing or un-configured, this causes "
            "events to be silently missed. This error stops appearing once %s is configured",
            missing_variable,
            missing_variable,
        )


if posthog_client is not None:
    ai_client = PostHogOpenAI(
        api_key=os.getenv("OPENAI_API_KEY"),
        posthog_client=posthog_client,
    )
else:
    ai_client = client


def ai_request_context():
    """Return the shared AI session and one trace ID for a production request."""
    if posthog_client is None:
        return {"llm_client": ai_client}
    return {
        "llm_client": ai_client,
        "posthog_trace_id": str(uuid.uuid4()),
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Flush PostHog events during application shutdown."""
    yield
    if posthog_client is not None:
        try:
            posthog_client.flush()
        except Exception:
            logger.warning("PostHog event flush failed during shutdown", exc_info=True)
    if posthog_log_provider is not None:
        try:
            posthog_log_provider.force_flush(timeout_millis=5000)
            posthog_log_provider.shutdown()
        except Exception:
            logger.warning("PostHog log flush failed during shutdown", exc_info=True)


app = FastAPI(lifespan=lifespan)
app.state.posthog = posthog_client

if posthog_client is not None:
    app.add_middleware(PosthogASGIMiddleware, client=posthog_client)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "https://tally-indol.vercel.app"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# below this, or "Other" category, flag for review
REVIEW_THRESHOLD = 0.6


def review_flag(conf, fit, primary):
    """Decide whether a row needs human review, and record WHY.

    conf = certainty of the primary theme *among the offered options*.
    fit  = how well the comment actually matches that theme in absolute terms.
    The confident-but-wrong case (a comment forced into the nearest theme when
    none truly fits) shows up as high conf + low fit — that is exactly what the
    fit gate is here to catch, since confidence alone won't.
    Returns (needs_review: bool, reason: str).
    """
    reasons = []
    if primary == "Other":
        reasons.append("no theme matched")
    if conf < REVIEW_THRESHOLD:
        reasons.append(f"low confidence {conf:.2f}")
    if fit < 0.6 and primary != "Other":   # fit only meaningful for a real theme
        reasons.append(f"low fit {fit:.2f}")
    return (len(reasons) > 0, "; ".join(reasons))


def detect_column_roles(df):
    """Classify each column as text / categorical / date / id / numeric
    Heuristic-first; ambiguous ones get marked for optional AI tie-break."""
    roles = []
    n = len(df)
    for col in df.columns:
        s = df[col].dropna()
        if len(s) == 0:
            roles.append({"name": col, "role": "skip", "reason": "empty"})
            continue

        nunique = s.nunique()

        is_date = False
        try:
            pd.to_datetime(s.astype(str), errors="raise", format="mixed")
            is_date = True
        except Exception:
            is_date = False

        avg_len = s.astype(str).str.len().mean()
        numeric = pd.api.types.is_numeric_dtype(s) or s.astype(str).str.match(r"^-?\d+\.?\d*$").all()

        if is_date:
            role, reason = "date", "looks like dates"
        elif nunique >= n * 0.9 and avg_len < 30:
            role, reason = "id", "nearly all values unique"
        elif 2 <= nunique <= 15 and avg_len < 30:
            role, reason = "categorical", f"{nunique} distinct values — good for grouping"
        elif numeric:
            role, reason = "numeric", "continuous numbers - not directly groupable"
        elif avg_len >= 25:
            role, reason = "text", "long free-text — good to analyze"
        else:
            role, reason = "ambiguous", "unclear — short labels or mixed"

        roles.append({"name": col, "role": role, "reason": reason,
                      "avg_len": round(avg_len, 1), "nunique": int(nunique)})
    return roles

def ai_disambiguate(df, col, llm_client=client, posthog_trace_id=None):
    """AI tie-break for one ambiguous column: category label or free text?"""
    sample = df[col].dropna().astype(str).head(8).tolist()
    prompt = (
        f"Column values (sample): {sample}\n\n"
        "Is this column short CATEGORY labels (e.g. region, product, yes/no) "
        "or open-ended FREE TEXT feedback? Answer with one word: category or text."
    )
    try:
        completion_kwargs = {
            "model": MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
        }
        if posthog_trace_id is not None:
            completion_kwargs.update(
                posthog_trace_id=posthog_trace_id,
                posthog_properties={"$ai_session_id": f"process-{os.getpid()}"},
            )
        resp = llm_client.chat.completions.create(**completion_kwargs)
        ans = resp.choices[0].message.content.strip().lower()
        return "categorical" if "categor" in ans else "text"
    except Exception:
        return "categorical"  # safe default


def pick_text_column(df):
    """Pick the most likely text column from a dataframe."""
    # 1. Prefer columns with common comment-like names
    preferred = ["text", "comment", "comments", "feedback", "review",
                "response", "narrative", "message", "answer"]
    lower = {c.lower(): c for c in df.columns}

    for name in preferred:
        if name in lower:
            return lower[name]

    # 2. Otherwise, pick the column with the longest average text
    text_cols = df.select_dtypes(include="object").columns  # give all cols that contain text, not numbers

    if len(text_cols) == 0:
        raise ValueError("No text columns found in CSV.")

    avg_lengths = {c: df[c].dropna().astype(str).str.len().mean() for c in text_cols}
    return max(avg_lengths, key=avg_lengths.get)


def read_csv_robust(raw):
    """Try multiple strategies to read a messy CSV/Excel file"""
    import io

    # Layer 1: Standard CSV (handles properly quoted commas)
    try:
        return pd.read_csv(io.BytesIO(raw)), True
    except Exception:
        pass

    # Layer 1b: auto-detect tab, semicolon, pipe...
    try:
        return pd.read_csv(io.BytesIO(raw), sep=None, engine="python"), True
    except Exception:
        pass

    # Layer 1c: Excel
    try:
        return pd.read_excel(io.BytesIO(raw)), True
    except Exception:
        pass

    # Layer 2: one comment per line
    text = raw.decode("utf-8", errors="ignore")
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    if lines and len(lines[0]) < 40 and " " not in lines[0]:
        lines = lines[1:]   # drop a header-looking first line

    import re
    lines = [re.sub(r'^(\s*\d+\s*,\s*)+', '', l) for l in lines]

    return pd.DataFrame({"text": lines}), False

def parse_period(filename, idx):
    """'01_jan.csv' -> (1, 'jan'). Falls back to upload order"""
    base = filename.rsplit(".", 1)[0]
    m = re.match(r"^(\d+)[_\-\s]*(.*)$", base)
    if m:
        return int(m.group(1)), (m.group(2).strip() or base)
    return idx, base

"""
def chi_square_pvalue(table):
    table: list of rows, each a list of counts (segments x themes).
    returns p-value for independence. 

    rows = len(table)
    cols = len(table[0]) if rows else 0

    if rows < 2 or cols < 2:
        return None
    
    grand = sum(sum(r) for r in table)

    if grand == 0:
        return None
    
    row_tot = [sum(r) for r in table]
    col_tot = []
    for j in range(cols):
        total = 0
        for i in range(rows):
            total += table[i][j]

        col_tot.append(total)

    # expected = (row total * col total) / grand total
    chi2 = 0.0
    for i in range(rows):
        for j in range(cols):
            exp = row_tot[i] * col_tot[j] / grand
            if exp > 0:
                chi2 += (table[i][j] - exp) ** 2 / exp
    # degrees of freedom 
    dof = (rows - 1) * (cols - 1)

    # convert chi-square into z-score via Wilson-Hilferty normal approximation 
    # if p < 0.05, overall distribution of themes is diff between periods
    if dof <= 0:
        return None
    t = (chi2 / dof) ** (1/3)
    sd = (2/(9*dof)) ** 0.5
    z = (t - mean) / sd
    p = 1 - 0.5 * (1 + erf(z / (2 ** 0.5)))
    return round(max(0.0, min(1.0, p)), 4)
"""

@app.post("/detect_columns")
async def detect_columns(file: UploadFile = File(...)):
    raw = await file.read()
    df, clean = read_csv_robust(raw)

    if df is None or len(df) == 0:
        return {"error": "Could not read this file."}

    ai_context = ai_request_context()
    roles = detect_column_roles(df)
    # AI tie-break only for ambiguous ones
    for r in roles:
        if r["role"] == "ambiguous":
            r["role"] = ai_disambiguate(df, r["name"], **ai_context)
            r["reason"] = "classified by AI (was ambiguous)"

    text_cols = [r["name"] for r in roles if r["role"] == "text"]
    seg_cols = [r["name"] for r in roles if r["role"] == "categorical"]

    # best guesses
    if len(text_cols) > 0:
        default_text = text_cols[0]
    else:
        longest = roles[0]

        for role in roles:
            if role.get("avg_len", 0) > longest.get("avg_len", 0):
                longest = role

        default_text = longest["name"]

    column_detection_log = {
        "event": "columns_detected",
        "column_count": len(roles),
        "text_column_count": len(text_cols),
        "segment_column_count": len(seg_cols),
        "parsed_cleanly": clean,
    }
    if posthog_client:
        posthog_client.capture("columns_detected", properties=column_detection_log)
    if posthog_log_provider is not None:
        posthog_logs_logger.info("columns detected", extra=column_detection_log)

    return {
        "roles": roles,
        "text_columns": text_cols,
        "segment_columns": seg_cols,
        "default_text": default_text,
    }

@app.post("/analyze")
async def analyze(file: UploadFile = File(...), column: str = None, context: str = None):
    raw = await file.read()
    dataframe, parsed_cleanly = read_csv_robust(raw)
    if dataframe is None or len(dataframe) == 0:
        return {"error": "Could not read this file. Please upload a CSV or Excel file."}

    try:
        text_col = pick_text_column(dataframe) if not (column and column in dataframe.columns) else column
    except ValueError as e:
        return {"error": str(e)}

    comments = dataframe[text_col].dropna().astype(str).tolist()

    kept = dataframe.dropna(subset=[text_col]).reset_index(drop=True)
    segmentable = []
    for c in kept.columns:
        if c == text_col:
            continue
        nunique = kept[c].nunique(dropna=True)
        if 2 <= nunique <= 15 and nunique < len(kept):
            segmentable.append(c)
    metadata = (kept[segmentable].fillna("(missing)").astype(str).to_dict(orient="records")) if segmentable else []

    if len(comments) == 0:
        return {"error": "No comments found. The file appears to be empty or has no text in the detected column."}

    # --- Pass 1: main themes ---
    ai_context = ai_request_context()
    n_main = max(4, min(8, len(comments) // 12))
    main_themes = discover_themes(
        comments, n_themes=n_main, context=context, **ai_context
    )

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(
            pool.map(lambda c: classify_comment(c, main_themes, **ai_context), comments)
        )

    # Re-cluster ALL usable Other rows (fit is unreliable for the Other bucket; trust the
    # model's own "usable" judgment instead of a fit threshold).
    unmatched_idx = [i for i, r in enumerate(results)
                     if r.get("primary_theme") == "Other" and r.get("usable", True)]
    unmatched = [comments[i] for i in unmatched_idx]

    n_extra = min(3, len(set(unmatched)) // 5)
    secondary_themes = discover_secondary_themes(
        unmatched, main_themes, n_extra=n_extra, context=context, **ai_context
    )
    
    GENERAL_THEME = "General sentiment"
    all_themes = main_themes + secondary_themes
    if GENERAL_THEME not in all_themes:
        all_themes.append(GENERAL_THEME)

    if secondary_themes and unmatched_idx:
        with ThreadPoolExecutor(max_workers=10) as pool:
            reclassed = list(
                pool.map(lambda c: classify_comment(c, all_themes, **ai_context), unmatched)
            )
        for j, i in enumerate(unmatched_idx):
            r = reclassed[j]
            if r.get("primary_theme") != "Other":   # only overwrite if it now fits a real theme
                results[i] = r

    # --- Build rows ---
    out = []
    for i, r in enumerate(results):
        conf = r.get("confidence", 0.5)
        fit = r.get("fit", 0.5)
        primary = r.get("primary_theme", "Other")
        if primary == "Other":
            r["suggested_theme"] = ""
        usable = r.get("usable", True)
        suggest_exclude = (primary == "Other" and not usable)
        needs, reason = review_flag(conf, fit, primary)
        out.append({
            "comment": comments[i],
            "theme": primary,
            "secondary_themes": r.get("secondary_themes", []),
            "sentiment": r["sentiment"],
            "confidence": conf,
            "fit": fit,
            "needs_review": needs,
            "review_reason": "not usable feedback" if suggest_exclude else reason,
            "suggest_exclude": suggest_exclude,
            "suggested_theme": r.get("suggested_theme", ""),
            "meta": metadata[i] if i < len(metadata) else {},
        })

    theme_counts = {t: 0 for t in all_themes}
    for r in out:
        if r["theme"] in theme_counts:
            theme_counts[r["theme"]] += 1

    mention_counts = {t: 0 for t in all_themes}
    for r in out:
        for t in [r["theme"]] + r.get("secondary_themes", []):
            if t in mention_counts:
                mention_counts[t] += 1

    sentiment_counts = Counter(r["sentiment"] for r in out)
    examples = {}
    for r in out:
        examples.setdefault(r["theme"], [])
        if len(examples[r["theme"]]) < 2:
            examples[r["theme"]].append(r["comment"])
    review_count = sum(1 for r in out if r["needs_review"])
    exclude_count = sum(1 for r in out if r["suggest_exclude"])

    import math
    def clean_nan(obj):
        if isinstance(obj, float) and math.isnan(obj):
            return None
        if isinstance(obj, dict):
            return {k: clean_nan(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [clean_nan(x) for x in obj]
        return obj

    analysis_log = {
        "event": "analysis_completed",
        "comment_count": len(out),
        "theme_count": len(all_themes),
        "secondary_theme_count": len(secondary_themes),
        "segment_column_count": len(segmentable),
        "review_count": review_count,
        "exclude_count": exclude_count,
        "parsed_cleanly": parsed_cleanly,
        "has_context": bool(context),
    }
    if posthog_client:
        posthog_client.capture("analysis_completed", properties=analysis_log)
    if posthog_log_provider is not None:
        posthog_logs_logger.info("analysis completed", extra=analysis_log)

    return clean_nan({
        "total": len(out),
        "context": context or "",
        "text_column": text_col,
        "segmentable_columns": segmentable,
        "clean_parse": parsed_cleanly,
        "themes": all_themes,          # main + secondary, no "Other"
        "main_themes": main_themes,
        "secondary_themes": secondary_themes,
        "primary_top_n": n_main,       # chart shows this many top themes
        "theme_counts": dict(theme_counts),
        "mention_counts": dict(mention_counts),
        "sentiment_counts": dict(sentiment_counts),
        "examples": examples,
        "results": out,
        "review_count": review_count,
        "exclude_count": exclude_count,
    })

@app.post("/analyze_stream")
async def analyze_stream(file: UploadFile = File(...), column: str = None):
    raw = await file.read()

    dataframe, parsed_cleanly = read_csv_robust(raw)
    if dataframe is None or len(dataframe) == 0:
        return {"error": "Could not read this file. Please upload a CSV or Excel file."}

    try:
        text_col = pick_text_column(dataframe) if not (column and column in dataframe.columns) else column
    except ValueError as e:
        return {"error": str(e)}

    comments = dataframe[text_col].dropna().astype(str).tolist()

    if len(comments) == 0:
        return {"error": "No comments found. The file appears to be empty or has no text in the detected column."}

    ai_context = ai_request_context()

    def event_stream():
        # 1. Discover themes (once)
        n = max(2, min(6, len(comments) // 3))  # scale theme count to data size
        themes = discover_themes(comments, n_themes=n, **ai_context)

        yield sse({"type": "themes", "themes": themes,
                   "total": len(comments), "text_column": text_col,
                   "clean_parse": parsed_cleanly})

        # 2. Classify each comment & stream progress updates
        results = []
        for i, c in enumerate(comments):
            r = classify_comment(c, themes, **ai_context)
            conf = r.get("confidence", 0.5)
            fit = r.get("fit", 0.5)
            # FIX: classify_comment returns "primary_theme", not "theme"
            primary = r.get("primary_theme", r.get("theme", "Other"))
            needs, reason = review_flag(conf, fit, primary)
            row = {
                "comment": c,
                "theme": primary,
                "sentiment": r["sentiment"],
                "confidence": conf,
                "fit": fit,
                "needs_review": needs,
                "review_reason": reason,
            }
            results.append(row)
            yield sse({"type": "progress", "done": i + 1, "total": len(comments), "row": row})

        # 3. Final aggregates
        theme_counts = {t: 0 for t in themes}
        for r in results:
            theme_counts[r["theme"]] = theme_counts.get(r["theme"], 0) + 1
        sentiment_counts = dict(Counter(r["sentiment"] for r in results))
        review_count = sum(1 for r in results if r["needs_review"])

        streaming_analysis_log = {
            "event": "streaming_analysis_completed",
            "comment_count": len(results),
            "theme_count": len(themes),
            "review_count": review_count,
            "parsed_cleanly": parsed_cleanly,
        }
        if posthog_client:
            posthog_client.capture(
                "streaming_analysis_completed", properties=streaming_analysis_log
            )
        if posthog_log_provider is not None:
            posthog_logs_logger.info(
                "streaming analysis completed", extra=streaming_analysis_log
            )

        yield sse({"type": "done",
                   "total": len(results),
                   "text_column": text_col,
                   "clean_parse": parsed_cleanly,
                   "themes": themes,
                   "theme_counts": theme_counts,
                   "sentiment_counts": sentiment_counts,
                   "results": results,
                   "review_count": review_count})

    return StreamingResponse(event_stream(), media_type="text/event-stream")

@app.post("/analyze_trend")
async def analyze_trend(files: List[UploadFile] = File(...)):
    if len(files) < 2:
        return {"error": "Upload at least two files to compare periods."}

    # 1. Read every file into a period
    periods = []
    for idx, f in enumerate(files):
        raw = await f.read()
        df, clean = read_csv_robust(raw)

        if df is None or len(df) == 0:
            return {"error": f"Could not read '{f.filename}'."}

        try:
            text_col = pick_text_column(df)
        except ValueError:
            return {"error": f"No text column found in '{f.filename}'."}

        comments = df[text_col].dropna().astype(str).tolist()
        if not comments:
            return {"error": f"No comments found in '{f.filename}'."}

        order, name = parse_period(f.filename, idx)
        periods.append({"order": order, "name": name, "comments": comments,
                        "clean_parse": clean})

    periods.sort(key=lambda p: p["order"])

    # 2. ONE shared theme list, discovered from a pooled sample across all periods
    per_file = max(10, 150 // len(periods))
    pooled = []
    for p in periods:
        pooled.extend(p["comments"][:per_file])
    ai_context = ai_request_context()
    n = max(3, min(6, len(pooled) // 3))
    themes = discover_themes(pooled, n_themes=n, **ai_context)

    # 3. Classify every period against that same fixed list
    def classify_one(c):
        r = classify_comment(c, themes, **ai_context)
        return {
            "theme": r.get("primary_theme", r.get("theme", "Other")),
            "sentiment": r["sentiment"],
        }

    out_periods = []
    for p in periods:
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(classify_one, p["comments"]))

        total = len(results)
        counts = {t: 0 for t in themes}
        for r in results:
            counts[r["theme"]] = counts.get(r["theme"], 0) + 1
        shares = {t: round(c / total * 100, 1) for t, c in counts.items()}

        sent = {"negative": 0, "positive": 0, "neutral": 0}
        for r in results:
            sent[r["sentiment"]] = sent.get(r["sentiment"], 0) + 1

        out_periods.append({
            "name": p["name"],
            "order": p["order"],
            "total": total,
            "theme_counts": counts,
            "theme_shares": shares,
            "other_count": counts.get("Other", 0),
            "other_share": round(counts.get("Other", 0) / total * 100, 1),
            "sentiment_counts": sent,
            "sentiment_shares": {k: round(v / total * 100, 1) for k, v in sent.items()},
            "clean_parse": p["clean_parse"],
        })

    first, last = out_periods[0], out_periods[-1]
    all_themes = list(themes)

    has_other = False
    for period in out_periods:
        if period["other_count"] > 0:
            has_other = True
            break

    if has_other:
        all_themes.append("Other")

    significance = {}
    for t in all_themes:
        c1 = first["theme_counts"].get(t, 0)
        c2 = last["theme_counts"].get(t, 0)

        p = two_proportion_p(c1, first["total"], c2, last["total"])

        too_few = (c1 + c2) < 5

        significance[t] = {
            "p_value": p,
            "significant": (p is not None and p < 0.05 and not too_few),
            "too_few": too_few,
        }

    n_tested = len(all_themes)

    trend_analysis_log = {
        "event": "trend_analysis_completed",
        "period_count": len(out_periods),
        "comment_count": sum(period["total"] for period in out_periods),
        "theme_count": len(themes),
        "tested_theme_count": n_tested,
        "has_other_theme": has_other,
    }
    if posthog_client:
        posthog_client.capture("trend_analysis_completed", properties=trend_analysis_log)
    if posthog_log_provider is not None:
        posthog_logs_logger.info("trend analysis completed", extra=trend_analysis_log)

    return {
        "themes": themes,
        "periods": out_periods,
        "significance": significance,
        "n_tested": n_tested,
        "compared": [first["name"], last["name"]],
    }

def sse(obj):
    """Format a dict as one Server-Sent Event line."""
    return f"data: {json.dumps(obj)}\n\n"

# Observed diff / expected random variation
def two_proportion_p(c1, n1, c2, n2):
    """Two-sided z-test for difference in proportions. Return p-value"""
    if n1 == 0 or n2 == 0:
        return None

    p1, p2 = c1 / n1, c2 / n2
    pool = (c1 + c2) / (n1 + n2)
    se = sqrt(pool * (1 - pool) * (1 / n1 + 1 / n2))

    if se == 0:
        return 1.0

    z = (p1 - p2) / se

    from math import erf
    p = 2 * (1 - 0.5 * (1 + erf(abs(z) / sqrt(2))))
    return round(p, 4)