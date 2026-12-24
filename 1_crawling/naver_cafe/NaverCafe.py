"""
네이버 카페 통합검색 키워드 크롤러.

사용법:
    python login_setup.py                  # 최초 1회, 수동 로그인
    python NaverCafe.py --dry-run           # 검증용: 최대 50건, CSV 저장 없이 콘솔에만 출력
    python NaverCafe.py --dry-run --dry-run-limit 20
    python NaverCafe.py --headless          # 실제 전체 수집 (CSV 저장됨)
    python NaverCafe.py --limit 100 --headless

동작 개요 및 셀렉터 근거는 runbook.md 참고.
"""
import argparse
import csv
import json
import os
import random
import re
import shutil
import time
import urllib.parse
from datetime import datetime, timedelta

from bs4 import BeautifulSoup
from tqdm import tqdm
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By

csv.field_size_limit(10_000_000)  # 본문이 아주 긴 글이 있어 기본 128KB 제한을 늘려둠

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(BASE_DIR, "chrome_profile")
OUTPUT_CSV = os.path.join(BASE_DIR, "naver", "NaverCafeNew.csv")
LOG_PATH = os.path.join(BASE_DIR, "crawl.log")
SKIPPED_LINKS_PATH = os.path.join(BASE_DIR, "skipped_links.txt")

# 참고: 원래 15개 키워드(치매 부모~방문요양)는 이미 NaverCafeNew.csv에 수집
# 완료(또는 진행 중)이라 뺐다. 검색단계는 KEYWORDS에 있는 것만 도니까, 이미 끝난
# 키워드를 다시 넣으면 검색만 다시 돌고(느림) 링크는 어차피 중복이라 버려진다.
# 링크 기준 중복 제거(resume)는 KEYWORDS와 무관하게 NaverCafeNew.csv를 항상
# 읽어서 적용되므로, 여기 없는 키워드라도 과거에 수집된 링크는 안전하게 유지된다.
KEYWORDS = [
    "치매 재가", "치매 방문요양", "치매 집에서", "치매 혼자", "치매 독거", "치매 동거",
]

DEFAULT_LIMIT_PER_KEYWORD = None  # None = 제한 없음(새 글이 안 나올 때까지)
MIN_DATE = "20180101"
MAX_DATE = "20260901"  # 이 범위(MIN_DATE~MAX_DATE) 밖의 글은 수집 제외
SORT_MODE = "ACCURACY"  # "ACCURACY"(정확도순, od 파라미터 생략) | "RECENCY"(최신순, od=1)
SLEEP_MIN, SLEEP_MAX = 2.0, 3.0
MAX_SEARCH_PAGES = 200  # 안전장치 (실측: 정확도순은 p~80~140 근처에서 자연 소진)
MID_SUMMARY_EVERY = 50  # 50건마다 키워드별 중간 요약 출력
DEFAULT_DRY_RUN_LIMIT = 50

SEARCH_BASE = "https://section.cafe.naver.com/ca-fe/home/search/articles"

# --- 제외 카페 (치노사모) ---------------------------------------------------
EXCLUDED_CAFE_IDS = {"chinosamo"}
EXCLUDED_CLUB_IDS = {"10309086"}  # 검색 결과에서 실제 확인된 치노사모 clubid

# --- 관련성 점수 (저장 직전에만 적용) ---------------------------------------
DEMENTIA_WORDS = ["치매", "인지장애", "알츠하이머", "인지저하"]
CARE_WORDS = [
    "부모", "가족", "보호자", "간병", "돌봄", "요양", "엄마", "아빠",
    "시어머니", "시아버지", "장모", "어르신", "환자",
]
CONTEXT_WORDS = ["환자", "부모", "어머니", "아버지", "간병", "요양", "진단", "등급", "약", "증상"]
CONTEXT_WINDOW = 40

AD_EXCLUDE_WORDS = ["분양", "입소상담", "견적", "이벤트", "프리미엄", "원가", "홍보", "문의주세요"]
POLITICAL_EXCLUDE_WORDS = ["북괴", "남침", "5.18", "정권", "좌파", "우파", "태극기", "탄핵", "대통령"]
POLITICAL_EXCLUDE_THRESHOLD = 2

WEIGHT_DEMENTIA_MATCH = 1
WEIGHT_CARE_MATCH = 1
WEIGHT_CONTEXT_PROXIMITY = 2
PENALTY_PER_POLITICAL_WORD = 3
PENALTY_PER_AD_WORD = 3

# 3단 분기 임계값 (조정 가능). 느슨하게 잡아 진짜 고충 글이 실수로 버려지는 것을 최소화.
LOW_TH = 1   # 이 미만이면 무관 확실 -> 스킵
HIGH_TH = 4  # 이 이상이면 관련 확실 -> 관련성=True, 그 사이는 애매 -> 저장하되 관련성=False

# --- 본문 컨테이너 후보 (에디터 버전별) -------------------------------------
BODY_CONTAINER_SELECTORS = [
    "div.se-main-container",       # 스마트에디터 ONE (현재 표준)
    "div#tbody",                   # 구버전 게시판
    "div.ContentRenderer",
    "div.article_container",
]

BLOCK_TAGS = [
    "p", "div", "table", "tr", "td", "th", "tbody", "thead",
    "blockquote", "li", "h1", "h2", "h3", "h4", "h5", "h6",
]

EXPAND_BUTTON_XPATHS = [
    ".//button[contains(., '더보기')]",
    ".//a[contains(., '더보기')]",
    ".//button[contains(., '펼치기')]",
    ".//a[contains(., '펼치기')]",
]

BOILERPLATE_PATTERNS = [
    r"본\s*포스팅은[^\n]*(원고료|협찬)[^\n]*",
    r"이 포스트는[^\n]*(협찬|제공)[^\n]*작성[^\n]*",
    r"Copyright[^\n]*All rights reserved\.?",
    r"무단\s*전재\s*(및|·)?\s*재배포\s*금지",
]

# --- 접근 불가(가입/권한) 판별 문구 -----------------------------------------
# ⚠ runbook.md 5절 참고: 이번 조사에서 표본으로 확인한 글은 전부 공개글이라
# 실제 가입 요구 벽면 문구를 직접 캡처하지 못했다. 아래 목록은 네이버 카페의
# 일반적인 접근차단 안내 문구를 근거로 한 최선 추정치이며, 실제 사례를 만나면
# 로그(SKIP 문구)를 보고 즉시 보강해야 한다. '등급'류 단일 단어는 장기요양등급
# 등 크롤링 주제 자체에서도 흔히 나오는 단어라 일부러 넣지 않았다.
ACCESS_DENIED_MARKERS = [
    "카페 가입 후 이용",
    "가입 후 이용해주세요",
    "멤버만 볼 수 있는",
    "회원만 볼 수 있는",
    "이 게시판은 회원공개",
    "이 게시판은 멤버공개",
    "비공개 게시판입니다",
    "게시글을 볼 권한이 없습니다",
    "읽을 수 있는 권한이 없습니다",
    "등업 후 이용 가능",
    "삭제된 게시글입니다",
    "존재하지 않는 게시글",
]


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    tqdm.write(line)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def polite_sleep():
    time.sleep(random.uniform(SLEEP_MIN, SLEEP_MAX))


def make_driver(headless=False):
    options = Options()
    options.add_argument(f"--user-data-dir={PROFILE_DIR}")
    options.add_argument("--profile-directory=Default")
    options.add_argument("--window-size=1400,1200")
    options.add_argument("--lang=ko-KR")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    if headless:
        options.add_argument("--headless=new")
    return webdriver.Chrome(options=options)


def normalize_date(text, base_dt=None):
    """
    다양한 날짜 표기를 YYYYMMDD로 정규화.
    지원: '2026.09.01.', '2026.09.01. 13:23', '2026-09-01',
    '오늘', '어제', 'N일 전', 'N시간 전', 'N분 전', '방금'.
    실패 시 None.
    """
    if not text:
        return None
    text = text.strip()
    base_dt = base_dt or datetime.now()

    if "방금" in text:
        return base_dt.strftime("%Y%m%d")
    m = re.search(r"(\d+)\s*분\s*전", text)
    if m:
        return (base_dt - timedelta(minutes=int(m.group(1)))).strftime("%Y%m%d")
    m = re.search(r"(\d+)\s*시간\s*전", text)
    if m:
        return (base_dt - timedelta(hours=int(m.group(1)))).strftime("%Y%m%d")
    m = re.search(r"(\d+)\s*일\s*전", text)
    if m:
        return (base_dt - timedelta(days=int(m.group(1)))).strftime("%Y%m%d")
    if text.startswith("오늘"):
        return base_dt.strftime("%Y%m%d")
    if text.startswith("어제"):
        return (base_dt - timedelta(days=1)).strftime("%Y%m%d")

    m = re.match(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", text)
    if m:
        y, mo, d = m.groups()
        return f"{int(y):04d}{int(mo):02d}{int(d):02d}"

    m = re.match(r"(\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})", text)
    if m:
        yy, mo, d = m.groups()
        year = 2000 + int(yy)
        return f"{year:04d}{int(mo):02d}{int(d):02d}"

    return None


def compute_relevance(title, body):
    """
    제목+본문 기준 관련성 점수 계산.
    반환: (판정: "skip"|"weak"|"strong", 점수: int, 매칭키워드 문자열)
    """
    text = f"{title}\n{body}"
    dementia_hits = [w for w in DEMENTIA_WORDS if w in text]
    care_hits = [w for w in CARE_WORDS if w in text]
    political_hits = [w for w in POLITICAL_EXCLUDE_WORDS if w in text]
    ad_hits = [w for w in AD_EXCLUDE_WORDS if w in title]

    proximity_words = []
    for w in dementia_hits:
        idx = text.find(w)
        while idx != -1:
            window = text[max(0, idx - CONTEXT_WINDOW): idx + len(w) + CONTEXT_WINDOW]
            if any(cw in window for cw in CONTEXT_WORDS):
                proximity_words.append(w)
                break
            idx = text.find(w, idx + 1)

    score = (
        len(dementia_hits) * WEIGHT_DEMENTIA_MATCH
        + len(care_hits) * WEIGHT_CARE_MATCH
        + len(set(proximity_words)) * WEIGHT_CONTEXT_PROXIMITY
        - len(political_hits) * PENALTY_PER_POLITICAL_WORD
        - len(ad_hits) * PENALTY_PER_AD_WORD
    )

    # '치매'가 비유/욕설로만 쓰이고 돌봄·의료 맥락어가 전혀 없으면 추가 감점
    if dementia_hits and not proximity_words and not care_hits:
        score -= 2

    if len(political_hits) >= POLITICAL_EXCLUDE_THRESHOLD:
        score = min(score, LOW_TH - 1)  # 강제로 skip 구간

    penalty_words = political_hits + ad_hits
    match_list = dementia_hits + care_hits
    matched_str = f"match={match_list}, penalty={penalty_words}"

    if score < LOW_TH:
        verdict = "skip"
    elif score < HIGH_TH:
        verdict = "weak"
    else:
        verdict = "strong"

    return verdict, score, matched_str


def is_excluded_cafe(cafeid, clubid):
    if cafeid in EXCLUDED_CAFE_IDS:
        return True
    if clubid and str(clubid) in EXCLUDED_CLUB_IDS:
        return True
    return False


def parse_search_items(driver):
    """현재 검색 결과 페이지에서 아이템 목록을 파싱한다."""
    results = []
    items = driver.find_elements(By.CSS_SELECTOR, "div.ArticleItem")
    for it in items:
        try:
            nlog_raw = it.get_attribute("data-nlog-params")
            clubid = None
            if nlog_raw:
                try:
                    clubid = json.loads(nlog_raw).get("content_source0")
                except Exception:
                    clubid = None

            article_a = it.find_element(By.CSS_SELECTOR, ".article_item_wrap > a:not(.cafe_info)")
            href = article_a.get_attribute("href") or ""
            m = re.search(r"articleid%3D(\d+)", href)
            articleid = m.group(1) if m else None

            cafe_a = it.find_element(By.CSS_SELECTOR, "a.cafe_info")
            cafe_href = cafe_a.get_attribute("href") or ""
            cafeid = cafe_href.rstrip("/").split("/")[-1]

            title = it.find_element(By.CSS_SELECTOR, "strong.title").text.strip()
            date_text = it.find_element(By.CSS_SELECTOR, "span.date").text.strip()
            cafe_name = it.find_element(By.CSS_SELECTOR, "span.cafe_name").text.strip()
        except Exception:
            continue

        if not articleid or not cafeid:
            continue

        results.append({
            "title": title,
            "link": f"https://cafe.naver.com/{cafeid}/{articleid}",
            "date": normalize_date(date_text),
            "cafeid": cafeid,
            "clubid": clubid,
            "cafe_name": cafe_name,
        })
    return results


def search_keyword(driver, keyword, limit, excluded_counter):
    """
    키워드로 통합검색(SORT_MODE)을 페이지네이션하며 URL을 수집한다.
    정확도순(ACCURACY)은 날짜가 정렬 기준이 아니라서(실측 결과 날짜가 뒤섞여
    나옴) "오래된 글 나오면 중단" 같은 지름길을 쓸 수 없다. 대신
    MIN_DATE~MAX_DATE 범위 밖 글이나 제외카페 글은 건너뛰되 페이지네이션은
    계속 진행하고, 종료는 아래 기준으로만 판단한다:
    - limit(=None이면 무제한)을 채웠거나
    - 결과가 아예 없거나
    - 이번 페이지에 처음 보는 링크가 하나도 없는 경우(제외/범위밖 여부와
      무관하게) 2번 연속이면 종료.
    """
    results = []
    seen_in_kw = set()
    q = urllib.parse.quote(keyword)
    page = 1
    no_new_streak = 0
    od_param = "&od=1" if SORT_MODE == "RECENCY" else ""

    while page <= MAX_SEARCH_PAGES:
        if limit is not None and len(results) >= limit:
            break

        url = f"{SEARCH_BASE}?q={q}{od_param}&p={page}"
        driver.get(url)
        polite_sleep()

        items = parse_search_items(driver)
        if not items:
            log(f"[search] '{keyword}' p={page}: 결과 없음, 종료")
            break

        new_raw_count = 0
        for r in items:
            if r["link"] in seen_in_kw:
                continue
            seen_in_kw.add(r["link"])
            new_raw_count += 1

            if is_excluded_cafe(r["cafeid"], r["clubid"]):
                excluded_counter[0] += 1
                continue

            date_norm = r["date"]
            if date_norm is None or date_norm < MIN_DATE or date_norm > MAX_DATE:
                continue

            results.append(r)
            if limit is not None and len(results) >= limit:
                break

        log(f"[search] '{keyword}' p={page}: 신규 {new_raw_count}건(원본), 범위내 누적 {len(results)}건")

        if new_raw_count == 0:
            no_new_streak += 1
        else:
            no_new_streak = 0
        if no_new_streak >= 2:
            log(f"[search] '{keyword}': 새 링크 없음 반복, 검색 종료")
            break

        page += 1

    if limit is not None:
        results = results[:limit]
    for idx, r in enumerate(results, start=1):
        r["idx_in_keyword"] = idx
    return results


def collect_all(driver, keywords, limit_per_keyword, stop_at_total=None):
    """
    키워드별 검색 후 링크 기준으로 dedup.
    stop_at_total이 주어지면(--dry-run용) 전체 누적 결과가 그 값에 도달하는
    즉시 남은 키워드는 검색하지 않고 멈춘다(검증 단계에서 15개 키워드 전부를
    끝까지 훑느라 시간을 낭비하지 않기 위함).
    """
    all_results = []
    seen_links = set()
    kw_total = len(keywords)
    excluded_counter = [0]
    for kw_idx, kw in enumerate(keywords, start=1):
        if stop_at_total is not None and len(all_results) >= stop_at_total:
            log(f"[dry-run] 목표 {stop_at_total}건 도달, 나머지 키워드는 검색 생략")
            break

        per_kw_limit = limit_per_keyword
        if stop_at_total is not None:
            remaining = stop_at_total - len(all_results)
            per_kw_limit = remaining if limit_per_keyword is None else min(limit_per_keyword, remaining)

        log(f"=== [{kw_idx}/{kw_total}] 키워드 검색 시작: '{kw}' (상한 {per_kw_limit or '없음'}) ===")
        kw_results = search_keyword(driver, kw, per_kw_limit, excluded_counter)
        new_count = 0
        for r in kw_results:
            r["keyword_idx"] = kw_idx
            r["keyword_total"] = kw_total
            r["keyword"] = kw
            if r["link"] in seen_links:
                continue
            seen_links.add(r["link"])
            all_results.append(r)
            new_count += 1
        log(f"=== [{kw_idx}/{kw_total}] '{kw}': 검색 {len(kw_results)}건, 신규(dedup 후) {new_count}건 ===")
    return all_results, excluded_counter[0]


def expand_more_content(driver):
    try:
        containers = driver.find_elements(By.CSS_SELECTOR, "div.se-main-container, div#tbody")
    except Exception:
        return
    if not containers:
        return
    container = containers[0]
    for xp in EXPAND_BUTTON_XPATHS:
        try:
            btns = container.find_elements(By.XPATH, xp)
        except Exception:
            continue
        for b in btns:
            try:
                if b.is_displayed():
                    driver.execute_script("arguments[0].click();", b)
                    time.sleep(0.5)
            except Exception:
                pass


def pick_best_body_element(soup):
    candidates = []
    for sel in BODY_CONTAINER_SELECTORS:
        candidates.extend(soup.select(sel))
    if not candidates:
        return None, 0
    best_el, best_len, best_img_count = None, -1, 0
    for el in candidates:
        text_len = len(el.get_text(strip=True))
        if text_len > best_len:
            best_el = el
            best_len = text_len
            best_img_count = len(el.find_all("img"))
    return best_el, best_img_count


def block_html_to_text(el):
    for br in el.find_all("br"):
        br.replace_with("\n")
    for tag in el.find_all(BLOCK_TAGS):
        tag.append("\n")
    text = el.get_text()
    text = text.replace("\xa0", " ").replace("&nbsp;", " ")
    lines = [ln.strip() for ln in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def remove_boilerplate(text):
    for pat in BOILERPLATE_PATTERNS:
        text = re.sub(pat, "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = "\n".join(ln.rstrip() for ln in text.split("\n"))
    return text.strip()


def collect_comments(driver):
    """
    현재 switch_to.frame된 상태(iframe#cafe_main 내부)에서 댓글을 전부 수집한다.
    """
    for xp in EXPAND_BUTTON_XPATHS:
        try:
            btns = driver.find_elements(By.XPATH, "//div[contains(@class,'CommentBox')]" + xp[1:])
        except Exception:
            btns = []
        for b in btns:
            try:
                if b.is_displayed():
                    driver.execute_script("arguments[0].click();", b)
                    time.sleep(0.7)
            except Exception:
                pass

    soup = BeautifulSoup(driver.page_source, "html.parser")
    comments = []
    for li in soup.select("ul.comment_list > li.CommentItem"):
        text_el = li.select_one(".comment_text_box span.text_comment")
        if text_el:
            comments.append(text_el.get_text(separator=" ", strip=True))
    return comments


def fetch_post_detail(driver, url):
    """
    게시글 상세 페이지(iframe#cafe_main 내부)에서 제목/본문/댓글/날짜를 파싱한다.
    반환: dict 또는 접근불가/파싱실패 시 None.
    """
    driver.get(url)
    polite_sleep()

    iframes = driver.find_elements(By.TAG_NAME, "iframe")
    target_frame = None
    for fr in iframes:
        if fr.get_attribute("id") == "cafe_main" or fr.get_attribute("name") == "cafe_main":
            target_frame = fr
            break
    if target_frame is None:
        log(f"SKIP(접근불가/구조다름): {url}")
        return None

    driver.switch_to.frame(target_frame)
    try:
        expand_more_content(driver)

        frame_html = driver.page_source
        has_gate_text = any(marker in frame_html for marker in ACCESS_DENIED_MARKERS)
        if has_gate_text:
            log(f"SKIP(접근불가): {url}")
            return None

        soup = BeautifulSoup(frame_html, "html.parser")
        title_el = soup.select_one("h3.title_text")
        body_el, img_count = pick_best_body_element(soup)

        if title_el is None and body_el is None:
            log(f"SKIP(접근불가/컨테이너없음): {url}")
            return None

        title = title_el.get_text(strip=True) if title_el else ""

        if body_el is not None:
            for tag in body_el.find_all(["img", "script", "style"]):
                tag.decompose()
            body = remove_boilerplate(block_html_to_text(body_el))
            if not body and img_count > 0:
                log(f"[detail] 본문 이미지 전용으로 판단 (이미지 {img_count}개, 텍스트 없음): {url}")
        else:
            body = ""

        if not title and not body:
            log(f"SKIP(무관/본문없음): {url}")
            return None

        date_norm = None
        date_el = soup.select_one("div.article_info span.date")
        if date_el:
            date_norm = normalize_date(date_el.get_text(strip=True))

        comments = collect_comments(driver)

        return {"title": title, "body": body, "comments": comments, "date": date_norm}
    finally:
        driver.switch_to.default_content()


CSV_COLUMNS = ["제목", "본문", "댓글", "날짜", "링크", "매칭키워드", "관련성", "관련성_점수"]


def read_csv_header(csv_path):
    if not os.path.exists(csv_path):
        return None
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        try:
            return next(reader)
        except StopIteration:
            return None


def backup_existing_csv(csv_path):
    if not os.path.exists(csv_path):
        return None
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    base, ext = os.path.splitext(csv_path)
    backup_path = f"{base}_backup_{ts}{ext}"
    shutil.copy2(csv_path, backup_path)
    return backup_path


def read_existing_links(csv_path):
    if not os.path.exists(csv_path):
        return set()
    links = set()
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            link = row.get("링크")
            if link:
                links.add(link.strip())
    return links


def read_skipped_links(path):
    if not os.path.exists(path):
        return set()
    with open(path, "r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def append_skipped_link(path, link):
    with open(path, "a", encoding="utf-8") as f:
        f.write(link + "\n")
        f.flush()


def open_csv_writer(csv_path):
    is_new = not os.path.exists(csv_path)
    f = open(csv_path, "a", encoding="utf-8-sig", newline="")
    writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
    if is_new:
        writer.writeheader()
        f.flush()
    return f, writer


def print_dry_run_sample(n, item, detail, verdict, score, matched_str):
    print("=" * 70)
    print(f"[{n}] {item['keyword']} | {item['link']}")
    print(f"제목: {detail['title']}")
    print(f"날짜: {detail['date'] or item['date']}")
    print(f"관련성 판정: {verdict} (점수={score})  {matched_str}")
    body_preview = detail["body"][:200].replace("\n", " ")
    print(f"본문 미리보기: {body_preview}{'...' if len(detail['body']) > 200 else ''}")
    print(f"댓글 수: {len(detail['comments'])}")
    if detail["comments"]:
        print(f"댓글 예시: {detail['comments'][0][:80]}")


def run(keywords, limit_per_keyword, headless=False, dry_run=False, dry_run_limit=DEFAULT_DRY_RUN_LIMIT):
    """
    dry_run=True면 CSV/skipped_links.txt를 전혀 건드리지 않고, 최대
    dry_run_limit건만 수집·파싱·필터링해서 콘솔에 샘플로 출력한다.
    (검증용 — 실제 저장은 dry_run=False일 때만 일어난다.)
    """
    if dry_run:
        log(f"[dry-run] 검증 모드 시작 (최대 {dry_run_limit}건, CSV 저장 없음)")
        existing_links = set()
        skipped_links = set()
    else:
        os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)

        existing_header = read_csv_header(OUTPUT_CSV)
        if existing_header is not None and existing_header != CSV_COLUMNS:
            log(
                "[중단] 기존 CSV의 컬럼 구성이 현재 코드와 다릅니다. 이어붙이면 데이터가 깨지므로 실행을 중단합니다.\n"
                f"  기존 CSV 헤더: {existing_header}\n"
                f"  현재 코드 컬럼: {CSV_COLUMNS}"
            )
            return {"error": "column_mismatch"}

        backup_path = backup_existing_csv(OUTPUT_CSV)
        if backup_path:
            log(f"[backup] 기존 CSV 백업 완료: {backup_path}")

        existing_links = read_existing_links(OUTPUT_CSV)
        skipped_links = read_skipped_links(SKIPPED_LINKS_PATH)
        if existing_links:
            log(f"기존 CSV에서 이미 수집된 링크 {len(existing_links)}개 확인, 이어서 수집 시작")
        if skipped_links:
            log(f"[resume] 이전에 접근불가로 확인된 링크 {len(skipped_links)}건 확인, 재시도 건너뜀")

    csv_file, writer = (None, None) if dry_run else open_csv_writer(OUTPUT_CSV)

    saved_count = 0
    relevance_false_count = 0
    irrelevant_skip_count = 0
    permission_skip_count = 0
    already_saved_skip_count = 0

    driver = make_driver(headless=headless)
    try:
        stop_at_total = dry_run_limit if dry_run else None
        search_results, excluded_cafe_count = collect_all(driver, keywords, limit_per_keyword, stop_at_total=stop_at_total)
        if dry_run:
            search_results = search_results[:dry_run_limit]
        log(f"전체 dedup 후 URL 수: {len(search_results)} (제외카페 스킵: {excluded_cafe_count}건)")

        pbar = tqdm(search_results, desc="상세 수집(dry-run)" if dry_run else "상세 수집", unit="건")

        def update_postfix():
            pbar.set_postfix(
                저장=saved_count,
                관련성False=relevance_false_count,
                무관스킵=irrelevant_skip_count,
                권한스킵=permission_skip_count,
                제외카페=excluded_cafe_count,
            )

        processed_since_summary = 0

        for item in pbar:
            link = item["link"]
            kw_idx = item.get("keyword_idx", "?")
            kw_tot = item.get("keyword_total", len(keywords))
            pos = item.get("idx_in_keyword", "?")
            limit_label = limit_per_keyword or "무제한"
            progress_prefix = f"[키워드 {kw_idx}/{kw_tot}] '{item['keyword']}' - {pos}번째 (상한 {limit_label})"

            if not dry_run and (link in existing_links or link in skipped_links):
                already_saved_skip_count += 1
                update_postfix()
                continue

            try:
                detail = fetch_post_detail(driver, link)
            except Exception as e:
                log(f"{progress_prefix} ERROR: {e}")
                continue

            if detail is None:
                permission_skip_count += 1
                if not dry_run:
                    append_skipped_link(SKIPPED_LINKS_PATH, link)
                update_postfix()
                processed_since_summary += 1
            else:
                date_final = detail["date"] or item["date"]
                verdict, score, matched_str = compute_relevance(detail["title"], detail["body"])

                if dry_run:
                    print_dry_run_sample(saved_count + irrelevant_skip_count + 1, item, detail, verdict, score, matched_str)

                if verdict == "skip":
                    irrelevant_skip_count += 1
                    log(f"{progress_prefix} SKIP(무관): {score} {link}")
                    if not dry_run:
                        append_skipped_link(SKIPPED_LINKS_PATH, link)
                    update_postfix()
                    processed_since_summary += 1
                else:
                    relevant = (verdict == "strong")
                    if not relevant:
                        relevance_false_count += 1

                    row = {
                        "제목": detail["title"],
                        "본문": detail["body"],
                        "댓글": str(detail["comments"]),
                        "날짜": date_final,
                        "링크": link,
                        "매칭키워드": matched_str,
                        "관련성": relevant,
                        "관련성_점수": score,
                    }
                    if not dry_run:
                        writer.writerow(row)
                        csv_file.flush()
                        existing_links.add(link)
                    saved_count += 1
                    update_postfix()
                    log(f"{progress_prefix} {'(dry-run) ' if dry_run else ''}저장{'(가상)' if dry_run else ''} 완료 (관련성={relevant}, 점수={score}): {link}")
                    processed_since_summary += 1

            if not dry_run and processed_since_summary >= MID_SUMMARY_EVERY:
                processed_since_summary = 0
                log(
                    f"[중간요약] 저장 {saved_count} / 관련성False {relevance_false_count} / "
                    f"무관스킵 {irrelevant_skip_count} / 권한스킵 {permission_skip_count} / "
                    f"제외카페 {excluded_cafe_count}"
                )

        pbar.close()
    finally:
        driver.quit()
        if csv_file:
            csv_file.close()

    log(
        f"=== {'종료(dry-run, 저장 안 됨)' if dry_run else '종료'} ===\n"
        f"  저장(가상 포함) 글 수: {saved_count}\n"
        f"  (관련성=False 포함, False 건수: {relevance_false_count})\n"
        f"  무관 판정 스킵: {irrelevant_skip_count}\n"
        f"  접근불가(가입/권한) 스킵: {permission_skip_count}\n"
        f"  제외카페(치노사모) 스킵: {excluded_cafe_count}\n"
        f"  이미 처리되어 건너뜀(resume): {already_saved_skip_count}"
    )
    return {
        "saved": saved_count,
        "relevance_false": relevance_false_count,
        "irrelevant_skip": irrelevant_skip_count,
        "permission_skip": permission_skip_count,
        "excluded_cafe": excluded_cafe_count,
        "resume_skip": already_saved_skip_count,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT_PER_KEYWORD)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--dry-run", "--no-save", dest="dry_run", action="store_true",
                         help="CSV에 저장하지 않고 콘솔 샘플 출력만 (검증용)")
    parser.add_argument("--dry-run-limit", type=int, default=DEFAULT_DRY_RUN_LIMIT,
                         help="--dry-run일 때 처리할 최대 건수 (기본 50)")
    args = parser.parse_args()

    run(KEYWORDS, args.limit, headless=args.headless, dry_run=args.dry_run, dry_run_limit=args.dry_run_limit)
