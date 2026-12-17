import base64
import json
import re
import sys
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

from customer_followup_packet import last_shift_day
from customer_archive import MAIN, SH, shift
from playwright.sync_api import sync_playwright

AGENT = Path("D:/AI/畔色ERP系统/Web-Agent程序")
URL = "https://myseller.taobao.com/home.htm/app-customer-service/toolpage/Message"
FRAME = 'iframe[src*="market.m.taobao.com/app/qn/im-history-search/"]'
SESSION = "taobao_customer_history"


def need(ok, code):
    if not ok:
        raise ValueError(code)


def cookie_key(item):
    return item["name"], item["domain"], item.get("path", "/"), item.get("partitionKey")


def taobao_cookie(item):
    host = item.get("domain", "").lower().lstrip(".")
    return host == "taobao.com" or host.endswith(".taobao.com")


def restore(context, vault):
    # Only bootstrap once. Never mix a subsequent order export into a verified chat login.
    saved = vault.load_session(SESSION)
    source = "customer"
    if saved is None:
        need(not vault.session_meta(SESSION), "login_required")
        saved = vault.load_session("taobao")
        source = "initial"
    need(saved, "login_required")
    current = {cookie_key(c) for c in context.cookies()}
    now = time.time()
    missing = [c for c in saved.get("cookies", [])
               if taobao_cookie(c) and cookie_key(c) not in current
               and (c.get("expires", -1) == -1 or c["expires"] > now)]
    if missing:
        context.add_cookies(missing)
    return source, len(missing)


def save_verified_session(pg, day, phase):
    # Permanent cookies belong to Edge. Persist only this site's transient session,
    # in the existing OS-encrypted vault, after the roster and store have been checked.
    identity(pg)
    check_filters(pg.frame_locator(FRAME), day)
    if gated(pg):
        raise ValueError("verification_required")
    from app.vault import store

    try:
        cookies = [c for c in pg.context.cookies()
                   if taobao_cookie(c) and c.get("expires") == -1]
        if cookies:
            state = {"cookies": cookies, "origins": []}
            store.save_session(SESSION, state, note="customer-history-verified")
            saved = store.load_session(SESSION) == state
        else:
            saved = False
    except Exception:
        saved = False
    # No replay of a complete chat query on an unrelated vault error.
    if hasattr(pg, "customer_status"):
        pg.customer_status("session_checkpoint", phase=phase, session_saved=saved)


@contextmanager
def browser(*, interactive=False):
    sys.path.insert(0, str(AGENT))
    from app.vault import store

    with sync_playwright() as p:
        # Keep this signed-in browser isolated from both chat reception and order exports.
        profile = Path("D:/AI/畔色ERP系统/客服待办/历史查询专用Edge")
        context = p.chromium.launch_persistent_context(
            str(profile),
            channel="msedge",
            headless=not interactive,
            viewport={"width": 1440, "height": 950},
            accept_downloads=False,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
        )
        try:
            pg = context.pages[0] if context.pages else context.new_page()
            need(pg.url == "about:blank" and len(context.pages) == 1, "unexpected_tab")
            pg.customer_session = restore(context, store)
            pg.set_default_timeout(15000)
            pg.customer_background = not interactive
            yield pg
        finally:
            context.close()


def gated(pg):
    return any(
        re.search(r"_____tmd_|captcha|punish|/verify/", f.url, re.IGNORECASE)
        for f in pg.frames
    ) or (
        pg.frame_locator(FRAME).locator(".J_MIDDLEWARE_FRAME_WIDGET:visible").count()
        > 0
        if pg.locator(FRAME).count() == 1
        else False
    )


def guard(pg):
    """A single user challenge pauses extraction. Never retry a challenge or click it."""
    need(len(pg.context.pages) == 1, "unexpected_tab")
    if not gated(pg):
        return
    if hasattr(pg, "customer_status"):
        pg.customer_status("challenge_detected", phase=getattr(pg, "customer_phase", "open"))
    need(getattr(pg, "customer_background", False) is not True, "verification_required")
    need(not getattr(pg, "customer_verification", False), "verification_repeated")
    pg.customer_verification = True
    getattr(pg, "customer_status", print)("verification_required")
    until = time.monotonic() + 900
    while gated(pg):
        need(time.monotonic() < until, "verification_required")
        pg.wait_for_timeout(1500)
    # Do not re-submit a query. Wait for the original web view to settle.
    pg.wait_for_timeout(12000)
    need(not gated(pg), "verification_repeated")
    getattr(pg, "customer_status", print)("verification_cleared")


def identity(pg, url=URL):
    need(pg.url.split("?")[0].split("#")[0] == url, "login_or_redirect")
    guard(pg)
    text = pg.locator("body").inner_text()
    need("畔色木作" in text and MAIN in text, "shop_or_login_mismatch")


def wait_for_form(pg, frame):
    """Leave the original window open for the operator. Never click a login or refresh."""
    status = getattr(pg, "customer_status", print)
    waiting = False
    until = time.monotonic() + 45
    while True:
        if urlparse(pg.url).hostname in {"loginmyseller.taobao.com", "login.taobao.com"}:
            need(getattr(pg, "customer_background", False) is not True, "login_required")
            if not waiting:
                waiting = True
                status("login_required")
                until = time.monotonic() + 900
        elif frame.get_by_placeholder("起始日期").count():
            if waiting:
                status("login_returned")
            return
        elif gated(pg):
            guard(pg)
            until = time.monotonic() + 45
        need(time.monotonic() < until, "login_required" if waiting else "form_unavailable")
        pg.wait_for_timeout(1500)


def query(pg, day):
    staff = shift(day)
    need(date.fromisoformat(day) <= last_shift_day(), "closed_days_only")
    need(pg.url == "about:blank", "one_query_per_page")
    pg.customer_phase = "open_form"
    pg.goto(URL, wait_until="domcontentloaded", timeout=45000)
    f = pg.frame_locator(FRAME)
    wait_for_form(pg, f)
    identity(pg)
    pg.customer_phase = "fill_filters"
    submit(pg, f, day, staff)
    guard(pg)
    if not names(f.locator(".message-list-left")):
        # Some versions reset the entire form after a successful human verification.
        # Restore only an observed empty form, once. No reload, looping or challenge retry.
        need(getattr(pg, "customer_verification", False), "missing_roster")
        pg.wait_for_timeout(30000)
        guard(pg)
        identity(pg)
        if not names(f.locator(".message-list-left")):
            values = f.locator("input").evaluate_all("els=>els.map(e=>e.value)")
            need(
                len(values) == 4
                and not any(values[:2])
                and not f.locator('[class*="_chatWrap_"]').count(),
                "reset_requires_review",
            )
            submit(pg, f, day, staff)
            guard(pg)
    check_filters(f, day)
    return f


def submit(pg, f, day, staff):
    inputs = f.locator("input")
    need(inputs.count() == 4, "changed_form")
    inputs.nth(0).fill("")
    inputs.nth(1).fill(staff)
    f.get_by_placeholder("起始日期").click()
    picker = f.get_by_placeholder("YYYY-MM-DD")
    picker.nth(1).wait_for()
    for field in (picker.nth(0), picker.nth(1)):
        field.click()
        field.fill(day)
        field.press("Tab")
        pg.wait_for_timeout(300)
    f.get_by_text("确定", exact=True).click()
    f.get_by_text("确定", exact=True).wait_for(state="hidden")
    pg.wait_for_timeout(350)
    check_filters(f, day)
    guard(pg)
    pg.customer_phase = "wait_roster"
    f.get_by_role("button", name="查询", exact=True).click()
    left = f.locator(".message-list-left")
    until = time.monotonic() + 40
    while not left.locator(".results-list").count():
        if gated(pg):
            guard(pg)
            return
        if time.monotonic() >= until:
            check_filters(f, day)
            identity(pg)
            if f.get_by_text("没有搜索到查询的聊天消息", exact=True).is_visible():
                raise ValueError("roster_pending")
            raise ValueError("empty_or_incomplete_query")
        pg.wait_for_timeout(800)
    # Wait only for the original selection. Never click the first customer twice.
    until = time.monotonic() + 12
    while left.locator(".results-list-active").count() != 1:
        guard(pg)
        need(time.monotonic() < until, "selection_not_ready")
        pg.wait_for_timeout(350)


def check_filters(f, day):
    need(
        f.locator("input").evaluate_all("els=>els.map(e=>e.value)")
        == ["", shift(day), day, day],
        "invalid_filters",
    )


def names(left):
    return left.locator(".results-list").all_text_contents()


def roster(pg, f):
    left = f.locator(".message-list-left")
    people = names(left)
    need(
        people and len(set(people)) == len(people) and all(n.strip() for n in people),
        "empty_or_duplicate_roster",
    )
    covered = set()
    shots = []
    y = 0
    left.scroll_into_view_if_needed()
    for j in range(150):
        left.evaluate("(el,y)=>el.scrollTop=y", y)
        pg.wait_for_timeout(260)
        pos, h, full, visible = left.evaluate("""el=>{
            const top=el.getBoundingClientRect().top;
            return [el.scrollTop,el.clientHeight,el.scrollHeight,
                Array.from(el.querySelectorAll('.results-list'),(x,i)=>{
                    const b=x.getBoundingClientRect();
                    return b.top>=top && b.bottom<=top+el.clientHeight+1 ? i : -1
                }).filter(i=>i>=0)]
        }""")
        need(h >= 100 and (j or pos == 0), "roster_not_visible")
        shots.append(base64.b64encode(left.screenshot(type="jpeg")).decode())
        covered.update(visible)
        if pos + h >= full - 2:
            pg.wait_for_timeout(500)
            need(
                left.evaluate("e=>e.scrollTop+e.clientHeight>=e.scrollHeight-2"),
                "list_grew",
            )
            break
        y = pos + int(h * 0.65)
    else:
        raise ValueError("too_many_screens")
    need(
        people == names(left) and covered == set(range(len(people))), "roster_coverage"
    )
    return people, shots


# Use the same displayed message blocks and fields as the manual archive.
READ = r"""el=>{
    let date='',lines=[];
    for(const n of el.querySelectorAll('[class*="_groupTime_"],[class*="_chatWrap_"]')){
        if(n.className.includes('_groupTime_')){date=n.innerText.trim();continue}
        const s=n.innerText.trim().split('\n'),at=s.shift(),author=s.pop();
        lines.push({date,at,author,text:s.join(' '),image:!!n.querySelector('img')});
    }
    return {lines,end:el.innerText.trim().endsWith('没有更多内容了')}
}"""


def extract(lines, name, day):
    selected = [m for m in lines if m["date"] == day]
    need(
        selected and all(re.fullmatch(r"\d\d:\d\d:\d\d", m["at"]) for m in selected),
        "bad_date",
    )
    need(
        all(
            m["author"] in (name, MAIN, "服务助手")
            or m["author"].startswith(MAIN + ":")
            for m in lines
        ),
        "bad_speaker",
    )
    need(all(re.fullmatch(r"\d{4}-\d\d-\d\d", m["date"]) for m in lines), "unknown_day")
    need(
        [m["at"] for m in selected] == sorted(m["at"] for m in selected),
        "message_order",
    )
    return selected


def conversation(pg, f, name, day):
    left = f.locator(".message-list-left")
    right = f.locator(".message-list-right")
    current = left.locator(".results-list-active")
    guard(pg)
    before = right.evaluate(READ)
    changed = current.count() != 1 or current.inner_text() != name
    # Search already selects the first conversation. A second click repeats the request.
    if changed and current.count() == 0 and before["lines"]:
        raise ValueError("selection_not_ready")
    if changed:
        pg.wait_for_timeout(3500)
        guard(pg)
        left.get_by_text(name, exact=True).click(timeout=7000)
    if (
        not changed
        and not before["lines"]
        and getattr(pg, "customer_verification", False)
    ):
        # After human verification the initial auto-selected row can remain blank.
        # Never refresh the form. Only select the row if it never received messages.
        pg.wait_for_timeout(18000)
        guard(pg)
        if not right.evaluate(READ)["lines"]:
            left.get_by_text(name, exact=True).click(timeout=7000)
    prefix = []
    for page in range(40):
        until = time.monotonic() + 20
        while True:
            pg.wait_for_timeout(550)
            if gated(pg):
                guard(pg)
                until = time.monotonic() + 20
            data = right.evaluate(READ)
            if (
                current.count() == 1
                and current.inner_text() == name
                and len(data["lines"]) > len(prefix)
                and (not changed or data != before)
            ):
                pg.wait_for_timeout(230)
                if data == right.evaluate(READ):
                    break
            need(
                time.monotonic() < until,
                "history_incomplete_or_unchanged"
                if data["lines"]
                else "no_messages_loaded",
            )
        lines = data["lines"]
        need(lines[: len(prefix)] == prefix, "discontinuous_pages")
        if data["end"]:
            need(current.inner_text() == name, "wrong_selection")
            return extract(lines, name, day)
        prefix = lines
        pg.wait_for_timeout(2000)
        guard(pg)
        # A new conversation may inherit the previous scroller's bottom position.
        if right.evaluate(
            "el=>el.scrollTop>0 && el.scrollTop+el.clientHeight>=el.scrollHeight-2"
        ):
            right.evaluate("el=>el.scrollTop=0")
            pg.wait_for_timeout(350)
        right.evaluate("el=>el.scrollTop=el.scrollHeight")
    raise ValueError("history_too_long")


def capture(pg, day, checkpoint=None):
    if hasattr(pg, "customer_status"):
        source, restored = pg.customer_session
        pg.customer_status("open_form", session_source=source, restored=restored)
    f = query(pg, day)
    pg.customer_phase = "read_roster"
    people, shots = roster(pg, f)
    save_verified_session(pg, day, "roster")
    pg.customer_phase = "read_conversations"
    rows = [None] * len(people)
    archive = [None] * len(people)
    if checkpoint is not None:
        checkpoint.mkdir(exist_ok=True, parents=True)
    for i in range(len(people)):
        name = people[i]
        check_filters(f, day)
        need(people == names(f.locator(".message-list-left")), "roster_changed")
        slot = checkpoint / f"conversation-{i}.json" if checkpoint is not None else None
        if slot and slot.exists():
            guard(pg)
            saved = json.loads(slot.read_bytes())
            need(
                saved["name"] == name
                and saved["day"] == day
                and saved["staff"] == shift(day),
                "changed_checkpoint",
            )
            lines = extract(saved["lines"], name, day)
        else:
            lines = conversation(pg, f, name, day)
            if slot:
                tmp = slot.with_suffix(".pending")
                tmp.write_text(
                    json.dumps(
                        {"name": name, "day": day, "staff": shift(day), "lines": lines},
                        ensure_ascii=False,
                    ),
                    encoding="utf8",
                )
                tmp.replace(slot)
        if hasattr(pg, "customer_status"):
            pg.customer_status("history", processed=i + 1, total=len(people))
        rows[i] = {
            "name": name,
            "end": True,
            "total": len(lines),
            "unknown": sum("请在客户端查看" in x["text"] for x in lines),
            "image": sum(x["image"] and not x["text"] for x in lines),
        }
        archive[i] = lines
    need(
        people == names(f.locator(".message-list-left")) and all(rows),
        "incomplete_names",
    )
    save_verified_session(pg, day, "complete")
    return {
        "staff": shift(day),
        "day": day,
        "rows": rows,
        "archive": archive,
        "shots": shots,
    }
