from __future__ import annotations
from pathlib import Path
from flask import Flask, request, render_template, redirect, url_for
import re
from typing import List, Dict, Any, Optional
from scraping import scrape_multi, PRICE_RE

BASE_DIR = Path(__file__).parent
app = Flask(__name__, template_folder=str(BASE_DIR))

def _parse_money(x: Any) -> Optional[float]:
    if x is None: return None
    if isinstance(x, (int, float)): return float(x)
    s = str(x)
    m = PRICE_RE.search(s.replace(",", ""))
    if not m: return None
    try:
        return float(m.group(1))
    except Exception:
        return None

@app.get("/clear")
def clear():
    return redirect(url_for("index"))

@app.route("/", methods=["GET", "POST"])
def index():
    form = {"code": "", "title": "", "req": "", "condition": "new"}
    ctx: Dict[str, Any] = {"form": form, "error": None, "results": [], "counts": None,
                           "amazon": None, "suggestion": None, "suggestion_source": None,
                           "reference": None, "meta": None}

    if request.method == "GET":
        return render_template("index.html", **ctx)

    # POST
    code = (request.form.get("code") or "").strip()
    title = (request.form.get("title") or "").strip()
    req = (request.form.get("req") or "").strip()
    condition = (request.form.get("condition") or "new").strip().lower()
    form.update({"code": code, "title": title, "req": req, "condition": condition})

    try:
        result = scrape_multi(code, title, condition=condition, visible=False)
    except Exception as e:
        ctx["error"] = f"Scraper error: {e}"
        return render_template("index.html", **ctx)

    rows: List[Dict] = result.get("rows", []) or []
    amazon = result.get("amazon")
    meta = result.get("meta", {})

    # Determine if the user entered a UPC
    is_url = bool(re.match(r"^https?://", code or "", re.I))
    digits_only = re.sub(r"\D", "", code or "")
    input_has_upc = (len(digits_only) >= 8) and not is_url

    # keep numeric rows
    valids = [r for r in rows if _parse_money(r.get("total")) is not None]
    # require UPC match if input was UPC
    used = [r for r in valids if (not input_has_upc) or r.get("upc_match")]

    amazon_price = (amazon or {}).get("price") or (amazon or {}).get("total")
    amazon_price = _parse_money(amazon_price) if amazon_price is not None else None

    def _pick(totals, anchor=None):
        if not totals:
            return None
        totals = [float(t) for t in totals]
        if anchor is not None:
            totals = sorted(totals, key=lambda x: abs(x - anchor))[:3]
        else:
            totals = sorted(totals)[:3]
        return round(sum(totals) / len(totals), 2)

    ebay_totals = [float(r["total"]) for r in used]
    suggestion = _pick(ebay_totals, anchor=amazon_price)
    suggestion_source = f"eBay ({len(ebay_totals)} comps)" if suggestion is not None else None
    reference = used[0]["url"] if suggestion and used else None

    if suggestion is None and amazon_price is not None:
        suggestion = round(amazon_price, 2)
        suggestion_source = "Amazon"
        reference = (amazon or {}).get("url")

    ctx.update({
        "results": used,
        "counts": {"raw": len(rows), "filtered": len(used)},
        "amazon": amazon,
        "suggestion": suggestion,
        "suggestion_source": suggestion_source,
        "reference": reference,
        "meta": meta,
    })

    if suggestion is None:
        ctx["error"] = "Not enough clean data to suggest a price."

    return render_template("index.html", **ctx)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
