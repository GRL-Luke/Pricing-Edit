from __future__ import annotations
import re, urllib.parse
from typing import Optional, Dict, List, Set, Tuple
from urllib.parse import quote_plus
from playwright.sync_api import sync_playwright, BrowserContext, Page

# ========= Shared =========

PRICE_RE = re.compile(r"\$?\s*([0-9]{1,5}(?:\.[0-9]{1,2})?)")
ASIN_RE  = re.compile(r"(?:/dp/|/gp/product/)([A-Z0-9]{10})", re.I)
EBAY_ITM_RE = re.compile(r"/itm/(\d{11,14})")

STOP = set("""
for with the and of to by from in on a an new pack packs filter filters water
large small medium size sizes count ct pcs piece pieces unit units cartridge
k-cup kcups kcups kcup kcups pods pod
""".split())

# Strong guard against per-unit contexts
_BAD_PER_UNIT = (
    " / count", "per count", "/count", " per ", "per unit", " per-unit",
    "/ ct", "/ct", "/ ea", "/ea", " / each", "/ each", "each",
    "/ oz", "/ounce", "/ ounce", "/ fl oz", "/ fluid ounce", "/floz",
    "/ lb", "/ pound", "/lb",
    "subscription", "subscribe", "business price", "priceperunit", "price per"
)

AMZ_BAD_CARD = ("replacement", "compatible", "fits", "for ")  # used only when expected_upc is set

def tokens(s: str) -> Set[str]:
    if not s: return set()
    t = re.sub(r"[^A-Za-z0-9]+"," ", s).lower().split()
    return {w for w in t if len(w) > 2 and w not in STOP}

def jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b: return 0.0
    return len(a & b) / float(len(a | b))

def parse_money(text: str) -> Optional[float]:
    if not text: return None
    m = PRICE_RE.search(text.replace(",", ""))
    if not m: return None
    try:
        return float(m.group(1))
    except Exception:
        return None

def normalize_upc(s: Optional[str]) -> Optional[str]:
    if not s: return None
    digits = re.sub(r"\D","", s)
    return digits if 8 <= len(digits) <= 14 else None

def _pack_qty_from_title(t: str) -> Optional[int]:
    if not t: return None
    t = t.lower()
    for pat in [
        r"\bpack of (\d+)\b", r"\b(\d+)[ -]?pack\b", r"(\d+)\s*pk\b",
        r"(\d+)\s*count\b", r"(\d+)\s*ct\b"
    ]:
        m = re.search(pat, t)
        if m:
            try: return int(m.group(1))
            except Exception: pass
    return None

def _dismiss(page: Page):
    for name in ["Accept", "I agree", "Got it", "Accept all", "OK"]:
        try:
            btn = page.get_by_role("button", name=name)
            if btn.is_visible(timeout=300):
                btn.click(timeout=300)
        except Exception:
            pass

# ========= Amazon =========

def _reject_per_unit_text(txt: str) -> bool:
    lt = (txt or "").lower()
    return any(b in lt for b in _BAD_PER_UNIT)

def _context_text(el) -> str:
    parts = []
    try:
        parts.append(el.inner_text() or "")
    except Exception:
        pass
    for _ in range(4):
        try:
            el = el.locator("xpath=..").first
            parts.append(el.inner_text() or "")
        except Exception:
            break
    return " ".join([p for p in parts if p])

def _context_html(el) -> str:
    try:
        return el.evaluate("(e)=>e.outerHTML") or ""
    except Exception:
        return ""

def _extract_amz_payable(page: Page) -> Optional[float]:
    sels = [
        "#apex_desktop .a-price .a-offscreen",
        "#corePriceDisplay_desktop_feature_div .a-price .a-offscreen",
        "span.a-price > span.a-offscreen",
        "#newAccordionRow .a-price .a-offscreen",
    ]
    for sel in sels:
        try:
            el = page.locator(sel).first
            if not el.is_visible(timeout=900):
                continue
            txt = (el.inner_text() or "").strip()
            ctx = _context_text(el)
            html = _context_html(el).lower()
            if _reject_per_unit_text(txt) or _reject_per_unit_text(ctx) or "priceperunit" in html:
                continue
            v = parse_money(txt)
            if v is not None and v >= 2:
                return v
        except Exception:
            continue
    return None

def _extract_upc_from_amazon_page(page: Page) -> Optional[str]:
    """Extract GTIN/UPC/EAN from Amazon product pages."""
    # Meta itemprops
    try:
        for sel in ["meta[itemprop='gtin14']", "meta[itemprop='gtin13']", "meta[itemprop='gtin12']"]:
            for el in page.query_selector_all(sel):
                val = (el.get_attribute("content") or "").strip()
                digits = re.sub(r"\D", "", val)
                if 8 <= len(digits) <= 20:
                    return digits
    except Exception:
        pass
    # JSON-LD
    try:
        for el in page.query_selector_all("script[type='application/ld+json']"):
            txt = el.inner_text() or ""
            for key in ["gtin14", "gtin13", "gtin12", "gtin"]:
                m = re.search(rf'"{key}"\s*:\s*"([^"]+)"', txt, re.I)
                if m:
                    digits = re.sub(r"\D", "", m.group(1))
                    if 8 <= len(digits) <= 20:
                        return digits
    except Exception:
        pass
    # Product details tables and page HTML
    try:
        html = page.locator("body").evaluate("(e)=>e.outerHTML") or ""
    except Exception:
        html = ""
    m = re.search(r"(?is)\b(UPC|GTIN|EAN)\b[^0-9a-z]{0,160}([0-9\-\s]{8,20})", html)
    if m:
        digits = re.sub(r"\D", "", m.group(2))
        if 8 <= len(digits) <= 20:
            return digits
    return None

def _extract_amz_list(page: Page) -> Optional[float]:
    """Return Amazon List Price only. Reject per-unit. Ensure list >= payable when payable known."""
    payable = _extract_amz_payable(page)

    # 1) Explicit "List Price"
    try:
        body_txt = page.locator("body").inner_text()
    except Exception:
        body_txt = ""
    if body_txt:
        m = re.search(r"(?is)\blist\s*price[^$]{0,80}\$([0-9][0-9,]*(?:\.[0-9]{2})?)", body_txt)
        if m:
            val = float(m.group(1).replace(",", ""))
            if val >= 2 and (payable is None or val >= payable * 0.95):
                return val

    # 2) Strike price candidates
    for sel in [
        "#corePriceDisplay_desktop_feature_div .a-text-price .a-offscreen",
        "#apex_desktop .a-text-price .a-offscreen",
        "span.a-price.a-text-price > span.a-offscreen",
        "span.a-text-price > span.a-offscreen",
        "span.priceBlockStrikePriceString",
    ]:
        try:
            el = page.locator(sel).first
            if not el.is_visible(timeout=900):
                continue
            txt = (el.inner_text() or "").strip()
            ctx = _context_text(el)
            html = _context_html(el).lower()
            if _reject_per_unit_text(txt) or _reject_per_unit_text(ctx) or "priceperunit" in html or "/" in ctx:
                continue
            v = parse_money(txt)
            if v is not None and v >= 2 and (payable is None or v >= payable * 0.95):
                return v
        except Exception:
            continue

    # 3) "Was: $X"
    try:
        core = page.locator("#corePriceDisplay_desktop_feature_div").first
        region = (core.inner_text() or "") if core.is_visible(timeout=900) else ""
    except Exception:
        region = ""
    if region:
        m = re.search(r"(?i)\bwas[: ]\s*\$([0-9][0-9,]*(?:\.[0-9]{2})?)", region)
        if m:
            val = float(m.group(1).replace(",", ""))
            if val >= 2 and (payable is None or val >= payable * 0.95):
                return val

    # 4) Derive from "You Save" + payable
    try:
        save_el = page.locator("span#savingsPercentage, span#saveAmount, td.priceBlockSavingsString").first
        save_block = (save_el.inner_text() or "") if save_el.is_visible(timeout=900) else ""
    except Exception:
        save_block = ""
    save_val = parse_money(save_block) if save_block else None
    if save_val is not None and payable is not None:
        derived = payable + save_val
        if derived >= 2 and derived >= payable * 0.95:
            return derived

    return None

def _amazon_cards(page: Page, expected_upc: Optional[str]) -> List[Dict]:
    try:
        page.wait_for_selector("div.s-main-slot div[data-component-type='s-search-result']", timeout=25000)
    except Exception:
        return []
    cards = page.query_selector_all("div.s-main-slot div[data-component-type='s-search-result']")
    out = []
    for c in cards:
        try:
            sp = c.query_selector("span.s-label-popover-default, span.puis-sponsored-label-text")
            if sp and "sponsored" in (sp.inner_text() or "").strip().lower():
                continue
            a = c.query_selector("h2 a")
            href = a.get_attribute("href") if a else None
            title = (a.inner_text() or "").strip() if a else ""
            if expected_upc:
                lt = title.lower()
                if any(bad in lt for bad in AMZ_BAD_CARD):
                    continue  # skip obvious compatibles when searching by UPC
            asin  = (c.get_attribute("data-asin") or "").strip().upper() or None
            full_url = f"https://www.amazon.com/dp/{asin}?psc=1" if asin else (
                "https://www.amazon.com"+href if href and href.startswith("/") else href
            )
            out.append({"title": title, "url": full_url, "asin": asin})
        except Exception:
            continue
    return out

def _fetch_amazon_from_asin_ctx(context: BrowserContext, asin: str) -> Optional[Dict]:
    asin = (asin or "").strip().upper()
    if not asin or not re.fullmatch(r"[A-Za-z0-9]{10}", asin): return None
    page = context.new_page()
    try:
        page.goto(f"https://www.amazon.com/dp/{asin}?psc=1", timeout=20000, wait_until="domcontentloaded")
        _dismiss(page)

        lprice = _extract_amz_list(page)
        if lprice is None:
            return None

        title = ""
        try:
            t = page.locator("#productTitle").first
            if t.is_visible(timeout=1200):
                title = (t.inner_text() or "").strip()
        except Exception:
            title = ""

        pack_qty = _pack_qty_from_title(title or "")
        return {
            "asin": asin,
            "url": page.url,
            "title": title,
            "list_price": lprice,
            "price": lprice,
            "total": lprice,
            "pack_qty": pack_qty,
        }
    finally:
        try: page.close()
        except Exception: pass

def _fetch_amazon_by_search_ctx(context: BrowserContext, query: str, max_candidates: int = 4,
                                expected_upc: Optional[str] = None) -> Optional[Dict]:
    page = context.new_page()
    try:
        page.goto(f"https://www.amazon.com/s?k={quote_plus(query)}", timeout=22000, wait_until="domcontentloaded")
        _dismiss(page)
        cards = _amazon_cards(page, expected_upc)
        if not cards: return None
        cards = sorted(cards, key=lambda c: (0 if c.get("asin") else 1))
        for cand in cards[:max_candidates]:
            prod = context.new_page()
            try:
                prod.goto(cand["url"], timeout=20000, wait_until="domcontentloaded")
                _dismiss(prod)

                # When searching by UPC, require exact GTIN match on the product page
                if expected_upc:
                    want = normalize_upc(expected_upc)
                    got = _extract_upc_from_amazon_page(prod)
                    if not got or got != want:
                        continue

                lprice = _extract_amz_list(prod)
                if lprice is None:
                    continue

                title = ""
                try:
                    t = prod.locator("#productTitle").first
                    if t.is_visible(timeout=1200):
                        title = (t.inner_text() or "").strip()
                except Exception:
                    title = ""

                pack_qty = _pack_qty_from_title(title or "")
                return {
                    "asin": cand.get("asin"),
                    "url": prod.url,
                    "title": title or cand.get("title"),
                    "list_price": lprice,
                    "price": lprice,
                    "total": lprice,
                    "pack_qty": pack_qty,
                }
            finally:
                try: prod.close()
                except Exception: pass
        return None
    finally:
        try: page.close()
        except Exception: pass

# ========= eBay =========

def _canon_itm(url: str) -> str:
    if not url: return ""
    m = EBAY_ITM_RE.search(url)
    return f"https://www.ebay.com/itm/{m.group(1)}" if m else ""

def _unwrap_ebay_url(href: str) -> Optional[str]:
    if not href: return None
    try:
        if "/p/" in href: return None
        canon = _canon_itm(href)
        if canon: return canon
        parsed = urllib.parse.urlparse(href)
        q = urllib.parse.parse_qs(parsed.query)
        for vals in q.values():
            for v in vals:
                u = urllib.parse.unquote(v)
                canon = _canon_itm(u)
                if canon: return canon
        u = urllib.parse.unquote(href)
        canon = _canon_itm(u)
        if canon: return canon
    except Exception:
        return None
    return None

def _is_brand_new_only(s: str) -> bool:
    s = (s or "").lower()
    return ("new" in s) and not any(x in s for x in ["open box", "refurb", "used", "seller refurbished"])


def _extract_upc_from_item_page(page: Page) -> Optional[str]:
    """Extract UPC/GTIN/EAN from eBay item pages.
    Handles late-rendered tabs, collapsed sections, iframes, and odd spacing.
    """
    def _norm(s: str) -> str:
        return (s or "").replace("\u00a0", " ").replace("\xa0", " ")
    # Try to reveal/ensure specifics are loaded
    try:
        # Nudge render and bring sections into view
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(400)
        for sel in ["div.x-about-this-item", "section[aria-labelledby*='about-this-item']", "div#viTabs_0_is"]:
            try:
                page.locator(sel).scroll_into_view_if_needed(timeout=800)
            except Exception:
                pass
        # Click tabs/buttons that often hide specs
        for label in ["About this item", "Item specifics"]:
            try:
                page.get_by_role("tab", name=label).first.click(timeout=1200)
                break
            except Exception:
                pass
        for name in ["See details", "Show more", "See more", "See full description", "Show full description"]:
            try:
                btn = page.get_by_role("button", name=name).first
                if btn.is_visible(timeout=800):
                    btn.click(timeout=800)
            except Exception:
                pass
        # Wait for any mention of UPC/EAN/GTIN to appear
        page.wait_for_selector("text=UPC, text=GTIN, text=EAN", timeout=5000)
    except Exception:
        pass

    # Helper to try both text and HTML of a region
    def _scan_container(sel: str) -> Optional[str]:
        try:
            loc = page.locator(sel).first
            if not loc.is_visible(timeout=1200):
                return None
            # Prefer inner_text since tables often render text-only
            txt = _norm(loc.inner_text() or "")
            m = re.search(r"(?is)\b(UPC|GTIN|EAN)\b[^0-9a-z]{0,160}([0-9\-\s]{8,20}|Does not apply)", txt)
            if m:
                val = m.group(2).strip()
                if "does not apply" not in val.lower():
                    digits = re.sub(r"\D", "", val)
                    if 8 <= len(digits) <= 20:
                        return digits
            # Fallback to HTML
            try:
                html = loc.evaluate("(e)=>e.outerHTML") or ""
            except Exception:
                html = ""
            html = _norm(html)
            m = re.search(r"(?is)\b(UPC|GTIN|EAN)\b[^0-9a-z]{0,160}([0-9\-\s]{8,20}|Does not apply)", html)
            if m:
                val = m.group(2).strip()
                if "does not apply" not in val.lower():
                    digits = re.sub(r"\D", "", val)
                    if 8 <= len(digits) <= 20:
                        return digits
        except Exception:
            return None
        return None

    containers = [
        "div.ux-layout-section--item-itemSpecifics",
        "div.ux-layout-section--item-itemSpecifics table",
        "div#viTabs_0_is",
        "div#vi-desc-maincntr",
        "div.x-about-this-item",
        "section[aria-labelledby*='about-this-item']",
        "div[data-testid='x-about-this-item']",
    ]
    for sel in containers:
        out = _scan_container(sel)
        if out:
            return out

    # Fallback: scan full BODY inner_text then HTML
    try:
        body_txt = _norm(page.locator("body").inner_text() or "")
    except Exception:
        body_txt = ""
    if body_txt:
        m = re.search(r"(?is)\b(UPC|GTIN|EAN)\b[^0-9a-z]{0,200}([0-9\-\s]{8,20}|Does not apply)", body_txt)
        if m:
            val = m.group(2).strip()
            if "does not apply" not in val.lower():
                return re.sub(r"\D","", val)

    try:
        html = page.locator("body").evaluate("(e)=>e.outerHTML") or ""
    except Exception:
        html = ""
    html = _norm(html)
    m = re.search(r"(UPC|EAN|GTIN)[^0-9]*([0-9]{8,20})", html, re.I)
    if m:
        return re.sub(r"\D", "", m.group(2))

    # Legacy descriptions inside iframes
    try:
        for fr in page.query_selector_all("iframe"):
            try:
                cf = fr.content_frame()
            except Exception:
                cf = None
            if not cf:
                continue
            try:
                html_if = cf.evaluate("(d)=>d.body ? d.body.outerHTML : ''")
            except Exception:
                try:
                    html_if = cf.locator("body").evaluate("(e)=>e.outerHTML")
                except Exception:
                    html_if = ""
            html_if = _norm(html_if or "")
            m = re.search(r"(UPC|EAN|GTIN)[^0-9]*([0-9]{8,20})", html_if, re.I)
            if m:
                return re.sub(r"\D", "", m.group(2))
    except Exception:
        pass
    return None

# ========= Main entry =========

def scrape_multi(
    code: str, title: Optional[str],
    condition: str = "new", prefer_amazon_first: bool = True,
    use_amazon: bool = True, pages: int = 1, retries: int = 2,
    attempts: int = 3, visible: bool = False
) -> Dict:
    """
    Amazon:
      - Accept only when a List Price is found. Total == list price. Reject per-unit.
      - When searching by UPC, require exact GTIN match on the product page and skip obvious compatibles.
    eBay:
      - If the input contains >=8 digits, enforce an exact UPC/GTIN/EAN match on the item page.
      - If strict pass finds nothing, run one relaxed fuzzy-title pass.
    """
    normalized_code = normalize_upc(code)

    # Strict gate whenever user typed 8+ digits anywhere
    digits_only = re.sub(r"\D", "", code or "")
    upc_gate = digits_only if len(digits_only) >= 8 else None

    with sync_playwright() as play:
        browser = play.chromium.launch(headless=not visible, args=["--disable-dev-shm-usage"])
        context = browser.new_context(
            locale="en-US",
            timezone_id="America/Los_Angeles",
            extra_http_headers={"Accept-Language":"en-US,en;q=0.9"},
        )
        # Block heavy resources
        def _route(route, req):
            if req.resource_type in {"image","stylesheet","font","media","websocket"}:
                return route.abort()
            return route.continue_()
        try:
            context.route("**/*", _route)
        except Exception:
            pass
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => false});")

        try:
            amazon_result = None
            asin_direct = None
            if code and code.startswith("http"):
                m = ASIN_RE.search(code)
                if m: asin_direct = m.group(1).upper()
            elif code and re.fullmatch(r"[A-Za-z0-9]{10}", code.strip()):
                asin_direct = code.strip().upper()

            if use_amazon:
                try:
                    if asin_direct:
                        amazon_result = _fetch_amazon_from_asin_ctx(context, asin_direct)
                except Exception:
                    amazon_result = None
                if not amazon_result and normalized_code:
                    try:
                        amazon_result = _fetch_amazon_by_search_ctx(
                            context, normalized_code, max_candidates=4, expected_upc=normalized_code
                        )
                    except Exception:
                        amazon_result = None
                if not amazon_result and title:
                    try:
                        amazon_result = _fetch_amazon_by_search_ctx(context, title, max_candidates=3, expected_upc=None)
                    except Exception:
                        amazon_result = None

            expected_pack_qty = amazon_result.get("pack_qty") if amazon_result else None

            # eBay strict or fuzzy
            rows: List[Dict] = []
            queries: List[str] = []
            if upc_gate:
                queries = [digits_only]  # exact UPC query
            else:
                amz_title = (amazon_result or {}).get("title") or title or ""
                if amz_title:
                    queries = [amz_title]
                    if expected_pack_qty and expected_pack_qty > 1:
                        pq = expected_pack_qty
                        queries += [f"{amz_title} {pq} pack", f"{amz_title} {pq}-pack", f"{amz_title} {pq}pk",
                                    f"pack of {pq} {amz_title}"]

            local_attempts = 1 if upc_gate else attempts

            for q in queries:
                attempt = 0
                while attempt < local_attempts:
                    attempt += 1
                    page = context.new_page()
                    try:
                        page.goto(f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(q)}",
                                  timeout=20000, wait_until="domcontentloaded")
                        _dismiss(page)

                        ok = False
                        for sel in ["ul.srp-results", "div.srp-results", "div.srp-controls"]:
                            try:
                                if page.locator(sel).first.is_visible(timeout=2000):
                                    ok = True; break
                            except Exception:
                                pass
                        if not ok:
                            continue

                        items = page.query_selector_all("li.s-item, div.s-item, div.s-item__wrapper")
                        opened_match = 0
                        for it in items:
                            a = it.query_selector("a.s-item__link, a.s-item__title, h3.s-item__title a, a[href*='/itm/']")
                            if not a: continue
                            raw_url = a.get_attribute("href"); url = _unwrap_ebay_url(raw_url)
                            if not url: continue
                            title_text = (a.inner_text() or "")
                            if title_text.strip().lower().startswith("shop on ebay"): continue
                            badge = it.query_selector("span.s-item__ad-badge-text")
                            if badge:
                                try:
                                    if "sponsored" in (badge.inner_text() or "").strip().lower(): continue
                                except Exception:
                                    pass
                            price_text_el = it.query_selector("span.s-item__price")
                            price_text = (price_text_el.inner_text()) if price_text_el else ""
                            if " to " in price_text.lower(): continue
                            price = parse_money(price_text)
                            if price is None: continue
                            ship_el = it.query_selector("span.s-item__shipping, span.s-item__logisticsCost")
                            ship_text = (ship_el.inner_text()) if ship_el else ""
                            shipping = 0.0 if (ship_text and "free" in ship_text.lower()) else parse_money(ship_text)
                            total = price + (shipping if shipping is not None else 0.0)
                            cond_el = it.query_selector("span.SECONDARY_INFO")
                            cond_text = (cond_el.inner_text()) if cond_el else ""
                            if condition.lower() == "new" and not _is_brand_new_only(cond_text or ""):
                                continue

                            if upc_gate:
                                prod = context.new_page()
                                try:
                                    prod.goto(url, timeout=20000, wait_until="domcontentloaded")
                                    _dismiss(prod)
                                    item_upc = _extract_upc_from_item_page(prod)
                                    if item_upc != upc_gate:
                                        continue
                                finally:
                                    try: prod.close()
                                    except Exception: pass

                            rows.append({
                                "title": title_text.strip(),
                                "price": price,
                                "shipping": shipping or 0.0,
                                "total": total,
                                "url": url,
                                "condition": cond_text.strip() if cond_text else "",
                                "upc_match": True,
                                "item_upc": item_upc,
                            })
                            opened_match += 1
                            if upc_gate and opened_match >= 6:
                                break
                        # Fuzzy similarity when not UPC-gated
                        if not upc_gate and (title or (amazon_result or {}).get("title")):
                            base = (title or (amazon_result or {}).get("title") or "")
                            base_toks = tokens(base)
                            filtered = []
                            for r in rows:
                                sim = jaccard(base_toks, tokens(r.get("title") or ""))
                                if sim < 0.45: continue
                                filtered.append(r)
                            rows = filtered or rows
                        break
                    finally:
                        try: page.close()
                        except Exception: pass

            # ---- Fallback: no strict UPC matches -> one relaxed fuzzy pass ----
            meta_gate_status = "strict_match" if upc_gate else "no_gate"
            if upc_gate and not rows:
                base_title = (amazon_result or {}).get("title") or title or digits_only
                if base_title:
                    meta_gate_status = "relaxed"
                    page = context.new_page()
                    try:
                        page.goto(f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(base_title)}",
                                  timeout=20000, wait_until="domcontentloaded")
                        _dismiss(page)

                        items = page.query_selector_all("li.s-item, div.s-item, div.s-item__wrapper")
                        for it in items:
                            a = it.query_selector("a.s-item__link, a.s-item__title, h3.s-item__title a, a[href*='/itm/']")
                            if not a: continue
                            raw_url = a.get_attribute("href"); url = _unwrap_ebay_url(raw_url)
                            if not url: continue
                            title_text = (a.inner_text() or "")
                            if title_text.strip().lower().startswith("shop on ebay"): continue
                            badge = it.query_selector("span.s-item__ad-badge-text")
                            if badge:
                                try:
                                    if "sponsored" in (badge.inner_text() or "").strip().lower(): continue
                                except Exception:
                                    pass
                            price_text_el = it.query_selector("span.s-item__price")
                            price_text = (price_text_el.inner_text()) if price_text_el else ""
                            if " to " in price_text.lower(): continue
                            price = parse_money(price_text)
                            if price is None: continue
                            ship_el = it.query_selector("span.s-item__shipping, span.s-item__logisticsCost")
                            ship_text = (ship_el.inner_text()) if ship_el else ""
                            shipping = 0.0 if (ship_text and "free" in ship_text.lower()) else parse_money(ship_text)
                            total = price + (shipping if shipping is not None else 0.0)
                            cond_el = it.query_selector("span.SECONDARY_INFO")
                            cond_text = (cond_el.inner_text()) if cond_el else ""

                            rows.append({
                                "title": title_text.strip(),
                                "price": price,
                                "shipping": shipping or 0.0,
                                "total": total,
                                "url": url,
                                "condition": cond_text.strip() if cond_text else "",
                            })
                            if len(rows) >= 40:
                                break

                        # similarity filter
                        base_toks = tokens(base_title)
                        filtered = []
                        for r in rows:
                            sim = jaccard(base_toks, tokens(r.get("title") or ""))
                            if sim < 0.45: continue
                            filtered.append(r)
                        rows = filtered or rows
                    finally:
                        try: page.close()
                        except Exception: pass
                else:
                    meta_gate_status = "strict_no_match"

            return {
                "rows": rows,
                "amazon": amazon_result,
                "meta": {
                    "count": len(rows),
                    "expected_pack_qty": expected_pack_qty,
                    "normalized_code": normalized_code,
                    "upc_gate": meta_gate_status,
                },
            }
        finally:
            try: context.close()
            except Exception: pass
            try: browser.close()
            except Exception: pass
