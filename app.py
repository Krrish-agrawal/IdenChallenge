import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from dotenv import load_dotenv
from playwright.async_api import (
    async_playwright,
    TimeoutError as PWTimeoutError,
    Page,
    BrowserContext,
)


# Paths & configuration

ROOT = Path(__file__).resolve().parent
STORAGE_FILE = ROOT / "storage_state.json"
OUTPUT_FILE = ROOT / "products.json"
DEBUG_DIR = ROOT / "debug"
DEBUG_DIR.mkdir(exist_ok=True)

load_dotenv()
EMAIL = os.getenv("EMAIL")
PASSWORD = os.getenv("PASSWORD")
TARGET_URL = os.getenv("TARGET_URL", "https://hiring.idenhq.com")
HEADLESS = os.getenv("HEADLESS", "false").lower() in ("1", "true", "yes")
TRACE_ENABLED = os.getenv("TRACE", "false").lower() in ("1", "true", "yes")
MAX_TIME_SECONDS = int(os.getenv("MAX_TIME_SECONDS", "0"))  # 0 -> unlimited

# Timeouts (ms)
SHORT = 2_000
MEDIUM = 6_000
LONG = 15_000
XLONG = 30_000

# Collection stop heuristics
STABLE_WINDOW = 8  # consecutive no-change passes before we stop for infinitescroll
MAX_SCROLL_ATTEMPTS = 600



# Utility helpers
async def dump_debug(page: Page, name: str) -> None:
    sshot = DEBUG_DIR / f"{name}.png"
    html = DEBUG_DIR / f"{name}.html"
    try:
        await page.screenshot(path=str(sshot), full_page=True)
    except Exception:
        pass
    try:
        html.write_text(await page.content(), encoding="utf-8")
    except Exception:
        pass
    print(f"Debug files: {sshot.name}, {html.name}")


def now_ms() -> int:
    return int(time.time() * 1000)


async def wait_for_ready(
    page: Page,
    selector: str,
    timeout: int = MEDIUM,
    *,
    state: str = "visible",
) -> bool:
    """General-purpose waiter that ensures the element exists & is usable.
    Returns True if ready, False otherwise.
    """
    try:
        await page.wait_for_selector(selector, timeout=timeout, state=state)
        return True
    except PWTimeoutError:
        return False
    except Exception:
        return False


async def safe_click(
    page: Page,
    targets: Sequence[str],
    *,
    timeout_each: int = MEDIUM,
    exact_text: bool = False,
) -> bool:
    """Try several ways to click a target safely."""
    for t in targets:
        try:
            # Prefer role/button first if it looks like a button label
            btn = page.get_by_role("button", name=t)
            if await btn.count():
                await btn.first.click(timeout=timeout_each)
                await page.wait_for_timeout(300)
                return True
        except Exception:
            pass
        try:
            locator = page.get_by_text(t, exact=exact_text)
            if await locator.count():
                await locator.first.click(timeout=timeout_each)
                await page.wait_for_timeout(300)
                return True
        except Exception:
            pass
        # CSS path fallback
        try:
            if await page.locator(t).count():
                await page.locator(t).first.click(timeout=timeout_each)
                await page.wait_for_timeout(300)
                return True
        except Exception:
            pass
    return False


async def safe_fill(page: Page, selectors: Sequence[str], value: str, *, timeout_each: int = MEDIUM) -> bool:
    for sel in selectors:
        try:
            if await page.locator(sel).count():
                await page.fill(sel, value, timeout=timeout_each)
                return True
        except Exception:
            continue
    return False


async def wait_for_table_rows(page: Page, min_rows: int = 1, timeout_ms: int = LONG) -> bool:
    """Wait until the table exists and has at least min_rows rows in tbody."""
    deadline = now_ms() + timeout_ms
    while now_ms() < deadline:
        try:
            # Ensure table exists
            if not await page.locator("table").count():
                await page.wait_for_timeout(200)
                continue
            rows = await page.eval_on_selector_all(
                "table tbody",
                "nodes => nodes.flatMap(t => Array.from(t.querySelectorAll('tr')).map(r => r.innerText.trim())).length"
            )
            if rows >= min_rows:
                return True
        except Exception:
            pass
        await page.wait_for_timeout(250)
    return False


async def parse_total_count_from_page(page: Page) -> Optional[int]:
    for _ in range(15):
        try:
            body = await page.inner_text("body")
            m = re.search(r"Showing\s+\d+\s+of\s+([0-9,]+)", body, flags=re.I)
            if m:
                return int(m.group(1).replace(",", ""))
        except Exception:
            pass
        await page.wait_for_timeout(250)
    return None


async def extract_table_from_dom(page: Page) -> List[Dict[str, Any]]:
    if not await page.locator("table").count():
        return []

    # Resolve headers (fallback to colN if missing)
    headers: List[str] = await page.evaluate(
        """
        () => {
          const ths = Array.from(document.querySelectorAll('table thead th'));
          if (ths.length === 0) {
            const first = document.querySelector('table tbody tr');
            if (!first) return [];
            return Array.from(first.querySelectorAll('td')).map((_, i) => `col${i}`);
          }
          return ths.map(th => th.innerText.trim() || '');
        }
        """
    )

    rows: List[List[str]] = await page.evaluate(
        """
        () => Array.from(document.querySelectorAll('table tbody tr')).map(tr =>
          Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim())
        )
        """
    )

    result: List[Dict[str, Any]] = []
    for r in rows:
        obj: Dict[str, Any] = {}
        for i, cell in enumerate(r):
            key = headers[i] if i < len(headers) and headers[i] else f"col_{i}"
            obj[key] = cell
        if obj:
            result.append(obj)
    return result


async def detect_has_pagination(page: Page) -> bool:
    selectors = [
        "nav[aria-label*='Pagination' i]",
        ".pagination",
        ".paginator",
        ".pagination-controls",
        "ul[role='navigation'] li[role='listitem']",
    ]
    for sel in selectors:
        try:
            if await page.locator(sel).count():
                return True
        except Exception:
            pass
    # Also detect standalone Next buttons commonly used in pagers
    next_labels = ["Next", ">", "›", "Next Page", "→"]
    for lab in next_labels:
        if await page.get_by_role("button", name=lab).count():
            return True
        if await page.get_by_text(lab, exact=False).count():
            return True
    return False


async def collect_table_with_pagination(page: Page) -> List[Dict[str, Any]]:
    print("Pagination controls detected; using paginated collector.")
    products: List[Dict[str, Any]] = []
    seen: set[str] = set()
    page_index = 0

    while True:
        page_index += 1
        await wait_for_table_rows(page, min_rows=1, timeout_ms=XLONG)
        current = await extract_table_from_dom(page)
        added = 0
        for p in current:
            key = json.dumps(p, sort_keys=True)
            if key not in seen:
                seen.add(key)
                products.append(p)
                added += 1
        print(f"Page {page_index}: +{added} (total {len(products)})")

        # Try click on explicit next buttons/links
        next_clicked = False
        for lab in ["Next", ">", "›", "Next Page", "→"]:
            try:
                btn = page.get_by_role("button", name=lab)
                if await btn.count():
                    # skip disabled
                    if await btn.first.get_attribute("disabled") is not None:
                        continue
                    await btn.first.click(timeout=MEDIUM)
                    await page.wait_for_load_state("networkidle", timeout=LONG)
                    await page.wait_for_timeout(350)
                    next_clicked = True
                    break
            except Exception:
                pass
            try:
                lnk = page.get_by_text(lab, exact=False)
                if await lnk.count():
                    await lnk.first.click(timeout=MEDIUM)
                    await page.wait_for_load_state("networkidle", timeout=LONG)
                    await page.wait_for_timeout(350)
                    next_clicked = True
                    break
            except Exception:
                pass
        if not next_clicked:
            # Also check if there is an explicit disabled next on the last page
            try:
                last_disabled = await page.locator("button[disabled]:has-text('Next')").count()
                if last_disabled:
                    break
            except Exception:
                pass
            print("No further pages detected.")
            break

    return products


async def scroll_lazy_table(page: Page) -> None:
    """Scrolls the most likely scrollable container, then the page as fallback."""
    try:
        await page.evaluate(
            """
            () => {
                const table = document.querySelector('table');
                if (!table) { window.scrollTo(0, document.body.scrollHeight); return; }
                let node = table.parentElement;
                while (node && node !== document.body) {
                    const cs = getComputedStyle(node);
                    const oy = cs.getPropertyValue('overflow-y');
                    if ((node.scrollHeight > node.clientHeight) && ['auto','scroll','visible'].includes(oy)) {
                        node.scrollTop = node.scrollHeight;
                        return;
                    }
                    node = node.parentElement;
                }
                window.scrollTo(0, document.body.scrollHeight);
            }
            """
        )
    except Exception:
        pass
    # Also try end-key and wheel to trigger observers
    try:
        await page.keyboard.press("End")
    except Exception:
        pass
    try:
        await page.mouse.wheel(0, 1200)
    except Exception:
        pass


async def collect_table_by_scrolling(
    page: Page,
    expected_total: Optional[int] = None,
    *,
    time_budget_s: int = 0,
) -> List[Dict[str, Any]]:
    print("Using improved scroll-to-load collector.")
    products: List[Dict[str, Any]] = []
    seen: set[str] = set()

    prev_count = -1
    stable = 0
    attempts = 0
    start_t = time.time()

    while attempts < MAX_SCROLL_ATTEMPTS:
        attempts += 1
        await scroll_lazy_table(page)
        await page.wait_for_timeout(500)
        await wait_for_table_rows(page, min_rows=1, timeout_ms=LONG)

        current = await extract_table_from_dom(page)
        added = 0
        for r in current:
            key = json.dumps(r, sort_keys=True)
            if key not in seen:
                seen.add(key)
                products.append(r)
                added += 1

        if added:
            print(f"Scroll {attempts}: +{added} (total {len(products)})")

        # 1) Hard stop if UI total is reached
        if expected_total and len(products) >= expected_total:
            print(f"Reached expected total {expected_total}.")
            break

        # 2) Stable window heuristic
        if len(products) == prev_count:
            stable += 1
            if stable >= STABLE_WINDOW:
                print("No new rows across stable window; stopping.")
                break
        else:
            stable = 0
        prev_count = len(products)

        # 3) Time budget stop (optional)
        if time_budget_s > 0 and (time.time() - start_t) >= time_budget_s:
            print(f"⏱️ Time budget {time_budget_s}s reached; stopping.")
            break

    return products


async def collect_all_products(page: Page) -> List[Dict[str, Any]]:
    total_expected = await parse_total_count_from_page(page)
    print(f"Detected total products (from page text): {total_expected}")

    # Prefer paginated flow if present
    if await detect_has_pagination(page):
        products = await collect_table_with_pagination(page)
    else:
        # Also consider load-more buttons and click them repeatedly before scrolling
        for t in ["Load more", "Show more", "Load More", "Show More", "Load more results"]:
            try:
                while await page.get_by_text(t, exact=False).count():
                    await page.get_by_text(t, exact=False).first.click(timeout=MEDIUM)
                    await page.wait_for_timeout(500)
            except Exception:
                pass
        products = await collect_table_by_scrolling(
            page,
            expected_total=total_expected,
            time_budget_s=MAX_TIME_SECONDS if MAX_TIME_SECONDS > 0 else 0,
        )

    # Final dedupe
    uniq: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for p in products:
        k = json.dumps(p, sort_keys=True)
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq



# Navigation & login
async def is_logged_in(page: Page) -> bool:
    # Two common indicators: CTA present or a nav with email marker
    for sel in ["text=Start Journey", "nav >> text=@", "text=Launch Challenge"]:
        try:
            if await page.locator(sel).first.is_visible():
                return True
        except Exception:
            continue
    return False


async def try_login(page: Page) -> bool:
    if not EMAIL or not PASSWORD:
        print("EMAIL and PASSWORD must be set in .env")
        return False
    try:
        await page.goto(TARGET_URL, wait_until="domcontentloaded")
        await page.wait_for_selector("form", timeout=LONG)

        email_selectors = [
            'input[name="email"]',
            'input[type="email"]',
            'input[placeholder*="name@" i]',
        ]
        password_selectors = [
            'input[name="password"]',
            'input[type="password"]',
            'input[placeholder*="Password" i]',
        ]

        await safe_fill(page, email_selectors, EMAIL)
        await safe_fill(page, password_selectors, PASSWORD)

        # Submit
        if not await safe_click(page, ['button[type="submit"]', "Sign in", "Sign In", "Log in", "Login"], exact_text=False):
            # Try pressing Enter as a fallback
            try:
                await page.keyboard.press("Enter")
            except Exception:
                pass

        # Wait for either success indicator or error
        try:
            await page.wait_for_selector("text=Start Journey", timeout=XLONG)
            print("Login successful")
            return True
        except PWTimeoutError:
            print("Login timeout; captured debug.")
            await dump_debug(page, "login_failed")
            return False
    except Exception as e:
        print("Login exception:", e)
        await dump_debug(page, "login_exception")
        return False


async def click_sequence_to_table(page: Page) -> None:
    # If on instructions page, click Launch Challenge
    await safe_click(page, ["Launch Challenge"], exact_text=True)
    await page.wait_for_timeout(400)

    steps: List[Tuple[Sequence[str], int]] = [
        (["Start Journey", "Start journey", "Start Journey →"], XLONG),
        (["Continue Search", "Continue search", "Continue"], LONG),
        (["Inventory Section", "Inventory section", "Inventory"], LONG),
        (["Show Product Table", "Show product table", "Show Table", "Reveal Table"], LONG),
    ]

    for labels, t_out in steps:
        if await page.locator("table").count():
            break
        await safe_click(page, labels)
        try:
            await page.wait_for_load_state("networkidle", timeout=t_out)
        except Exception:
            pass
        await page.wait_for_timeout(500)

    # Final assurance
    if not await wait_for_table_rows(page, min_rows=1, timeout_ms=XLONG):
        print("Table not detected or empty; saving debug.")
        await dump_debug(page, "no_table_found_final")



# Main flow

async def run_scraper() -> None:
    print("Starting Iden scraper (collect ALL rows)")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)
        context: Optional[BrowserContext] = None
        page: Optional[Page] = None

        try:
            # Reuse session if available
            if STORAGE_FILE.exists():
                print(f"Reusing storage state: {STORAGE_FILE.name}")
                context = await browser.new_context(storage_state=str(STORAGE_FILE))
            else:
                context = await browser.new_context()

            # Optional tracing
            if TRACE_ENABLED:
                await context.tracing.start(screenshots=True, snapshots=True, sources=True)

            page = await context.new_page()
            await page.goto(TARGET_URL, wait_until="domcontentloaded")

            if not await is_logged_in(page):
                print("Not logged in — attempting login")
                ok = await try_login(page)
                if not ok:
                    print("Login failed — exiting")
                    await dump_debug(page, "login_final_fail")
                    return
                try:
                    await context.storage_state(path=str(STORAGE_FILE))
                    print("Saved storage state.")
                except Exception as e:
                    print("Could not save storage state:", e)

            # Navigate to the table view
            await click_sequence_to_table(page)

            # Collect rows
            products = await collect_all_products(page)

            # Persist
            with open(OUTPUT_FILE, "w", encoding="utf-8") as fh:
                json.dump(products, fh, ensure_ascii=False, indent=2)
            print(f"Exported {len(products)} products to {OUTPUT_FILE}")

        except Exception as e:
            print("Unexpected exception:", e)
            if page is not None:
                try:
                    await dump_debug(page, "unexpected_error")
                except Exception:
                    pass
        finally:
            # Save trace if enabled
            if context is not None and TRACE_ENABLED:
                try:
                    await context.tracing.stop(path=str(DEBUG_DIR / "trace.zip"))
                    print("🧵 Saved trace to debug/trace.zip")
                except Exception:
                    pass
            # Close resources
            try:
                if context is not None:
                    await context.close()
            except Exception:
                pass
            try:
                await browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(run_scraper())
