"""
다음카페 키워드 검색 크롤러.

사용법:
    python login_setup.py          # 최초 1회, 수동 로그인
    python crawler.py              # 기본 설정으로 실행
    python crawler.py --limit 30   # 키워드당 상한 변경
    python crawler.py --headless   # 헤드리스 모드

중단 후 재실행하면 output.csv에 이미 있는 링크와 skipped_links.txt에 있는
(권한없음으로 확인된) 링크는 건너뛰고 이어서 수집한다.

동작 개요 및 셀렉터 근거는 runbook.md 참고.
"""
import argparse
import csv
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
OUTPUT_CSV = os.path.normpath(os.path.join(BASE_DIR, "..", "daumCafe.csv"))  # 실제 누적 파일 위치(DX_Project 루트)로 맞춤
LOG_PATH = os.path.join(BASE_DIR, "crawl.log")
SKIPPED_LINKS_PATH = os.path.join(BASE_DIR, "skipped_links.txt")

# 참고: 원래 15개 키워드 중 11개(치매 아빠~방문요양)는 이미 daumCafe.csv에
# 수집 완료되어 있어서 뺐다. 검색단계는 KEYWORDS에 있는 것만 도니까, 이미 끝난
# 키워드를 다시 넣으면 검색만 다시 돌고(느림) 링크는 어차피 중복이라 버려진다.
# 링크 기준 중복 제거(resume)는 KEYWORDS와 무관하게 daumCafe.csv를 항상 읽어서
# 적용되므로, 여기 없는 키워드라도 과거에 수집된 링크는 그대로 안전하게 유지된다.
KEYWORDS = [
    "치매 재가", "치매 방문요양", "치매 집에서", "치매 혼자", "치매 독거", "치매 동거",
]

DEFAULT_LIMIT_PER_KEYWORD = None  # None = 제한 없음(최대한 많이)
MIN_DATE = "20180101"
MAX_DATE = "20260831"  # 이 범위(MIN_DATE~MAX_DATE) 밖의 글은 수집 제외
SORT_MODE = "ACCURACY"  # "ACCURACY"(정확도순) | "RECENCY"(최신순)
SLEEP_MIN, SLEEP_MAX = 2.0, 3.0
MAX_SEARCH_PAGES = 150  # 안전장치: 키워드당 최대 검색 페이지 수 (정확도순은 페이지당 10건, 실측상 ~100페이지 근처에서 결과가 반복/고갈됨)
EST_SEC_PER_POST_LOW, EST_SEC_PER_POST_HIGH = 5, 7

SEARCH_BASE = "https://top.cafe.daum.net/_c21_/search/cafe-table"

# --- 관련성 필터 (저장 직전에만 적용, 수집/정렬/기간에는 영향 없음) ---------
DEMENTIA_WORDS = ["치매", "인지장애", "알츠하이머", "인지저하"]
CARE_WORDS = [
    "부모", "가족", "보호자", "간병", "돌봄", "요양", "엄마", "아빠",
    "시어머니", "시아버지", "장모", "어르신", "환자",
]
AD_EXCLUDE_WORDS = ["분양", "입소상담", "견적", "이벤트", "프리미엄", "원가", "홍보", "문의주세요"]

# 정치/시사 오탐 방지: 제목+본문에 이 단어가 POLITICAL_EXCLUDE_THRESHOLD개 이상
# (서로 다른 단어 기준) 등장하면 다른 조건과 무관하게 관련성=False로 강제.
POLITICAL_EXCLUDE_WORDS = ["북괴", "남침", "5.18", "정권", "좌파", "우파", "태극기", "탄핵", "대통령"]
POLITICAL_EXCLUDE_THRESHOLD = 2

# '치매' 등이 실제 질환/돌봄 맥락인지 확인하기 위한 근접 매칭용 맥락어.
# 치매군 단어 등장 위치 앞뒤 CONTEXT_WINDOW자 이내에 이 단어가 있으면 가중치 부여.
CONTEXT_WORDS = ["환자", "부모", "어머니", "아버지", "간병", "요양", "진단", "등급", "약", "증상"]
CONTEXT_WINDOW = 40

# 관련성 점수 가중치/임계값 (전부 조정 가능한 상수)
WEIGHT_DEMENTIA_MATCH = 1
WEIGHT_CARE_MATCH = 1
WEIGHT_CONTEXT_PROXIMITY = 2
PENALTY_PER_POLITICAL_WORD = 3
RELEVANCE_SCORE_THRESHOLD = 2  # 이 점수 이상이면 (그리고 하드 제외 규칙에 안 걸리면) 관련성=True

# --- 본문 컨테이너 후보 셀렉터 (에디터 버전에 따라 DOM이 다를 수 있어 여러 개 시도) ---
BODY_CONTAINER_SELECTORS = [
    "#bbs_contents #user_contents",
    "#bbs_contents .tx-content-container",
    "#bbs_contents .article_view",
    "#bbs_contents .board_post",
    "#bbs_contents .se-main-container",
    "#bbs_contents",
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
    ".//button[contains(., '전체보기')]",
    ".//a[contains(., '전체보기')]",
]

# 본문에서 제거할 광고/서명/카페 자동삽입 상용구. 정규식 패턴 리스트.
BOILERPLATE_PATTERNS = [
    r"이 글에는 쇼핑 커넥트 상품이 포함되어[^\n]*",
    r"본\s*포스팅은[^\n]*(원고료|협찬)[^\n]*",
    r"이 포스트는[^\n]*(협찬|제공)[^\n]*작성[^\n]*",
    r"Copyright[^\n]*All rights reserved\.?",
    r"무단\s*전재\s*(및|·)?\s*재배포\s*금지",
    r"본\s*카페는[^\n]*무단[^\n]*금지[^\n]*",
]

# --- 접근 불가(로그인/등급 필요) 판별 문구 ---------------------------------
# 주의: '등급', '가입', '레벨' 같은 단일 단어는 장기요양등급/카페가입 등
# 크롤링 대상 주제 자체에서도 자주 나오는 단어라 오탐(false skip)이 크다.
# 그래서 Daum 카페의 실제 접근차단 안내 페이지에만 나타나는 고정 문구로 판별한다.
ACCESS_DENIED_MARKERS = [
    "게시판 권한 안내",
    "아직 로그인을 하지 않으셨어요",
    "이상 읽기가 가능합니다",
    "권한이 없습니다",
    "삭제된 게시글",
    "존재하지 않는 게시글",
    "읽을 수 없는 게시글",
]


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    # tqdm.write()는 진행바가 떠 있으면 바를 지웠다가 이 줄을 찍고 다시 그려줘서
    # 진행바와 로그 줄이 서로 안 깨진다. 진행바가 없을 때는 그냥 print와 동일하게 동작.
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
    지원 형식: '2026.08.21', '26.08.21 19:45', '2026-08-21', '오늘 11:47',
    '어제 09:10', 'N분 전', 'N시간 전', '방금 전'.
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


def normalize_search_date(text):
    """검색 결과 목록의 날짜(YYYY.MM.DD)를 YYYYMMDD로 정규화."""
    return normalize_date(text)


def compute_relevance(title, body):
    """
    제목+본문에서 관련성을 점수화해서 판정한다.
    - 치매군/돌봄군 단어 매칭 수를 기본 점수로 삼고
    - 치매군 단어 주변(CONTEXT_WINDOW자 이내)에 돌봄/의료 맥락어가 있으면 가중치를 더하고
    - 정치/시사 단어가 섞여 있으면 감점(일정 개수 이상이면 강제로 False)한다.
    반환: (관련성: bool, 관련성_점수: int, 매칭키워드 문자열)
    """
    text = f"{title}\n{body}"
    dementia_hits = [w for w in DEMENTIA_WORDS if w in text]
    care_hits = [w for w in CARE_WORDS if w in text]
    political_hits = [w for w in POLITICAL_EXCLUDE_WORDS if w in text]

    proximity_words = []
    for w in dementia_hits:
        idx = text.find(w)
        found_nearby = False
        while idx != -1:
            window = text[max(0, idx - CONTEXT_WINDOW): idx + len(w) + CONTEXT_WINDOW]
            if any(cw in window for cw in CONTEXT_WORDS):
                found_nearby = True
                break
            idx = text.find(w, idx + 1)
        if found_nearby:
            proximity_words.append(w)

    score = (
        len(dementia_hits) * WEIGHT_DEMENTIA_MATCH
        + len(care_hits) * WEIGHT_CARE_MATCH
        + len(set(proximity_words)) * WEIGHT_CONTEXT_PROXIMITY
        - len(political_hits) * PENALTY_PER_POLITICAL_WORD
    )

    relevant = bool(dementia_hits) and bool(care_hits) and score >= RELEVANCE_SCORE_THRESHOLD

    if relevant and len(political_hits) >= POLITICAL_EXCLUDE_THRESHOLD:
        relevant = False
    if relevant and any(w in title for w in AD_EXCLUDE_WORDS):
        relevant = False

    match_list = dementia_hits + care_hits
    matched_str = f"match={match_list}, penalty={political_hits}"

    return relevant, score, matched_str


def search_keyword(driver, keyword, limit):
    """
    키워드로 카페글 검색(SORT_MODE)을 페이지네이션하며 URL을 수집한다.
    정확도순(ACCURACY)은 날짜가 정렬 기준이 아니라서 "오래된 글이 나오면 중단"
    같은 지름길을 쓸 수 없다 — 그 대신 MIN_DATE~MAX_DATE 범위 밖의 글은 그냥
    건너뛰고 페이지는 계속 돈다. 종료 조건은:
    - limit(=None이면 무제한)을 채웠거나
    - 결과가 아예 없거나
    - 이번 페이지에 처음 보는 링크가 하나도 없는 경우(검색 결과 끝에 도달하면
      같은 마지막 페이지가 반복 응답되는 것을 실측으로 확인) → 중단
    """
    results = []
    seen_raw_links = set()
    q = urllib.parse.quote(keyword)
    page = 1

    while (limit is None or len(results) < limit) and page <= MAX_SEARCH_PAGES:
        url = f"{SEARCH_BASE}?searchOpt=CAFE_ARTICLE&articleSortType={SORT_MODE}&q={q}&p={page}"
        driver.get(url)
        polite_sleep()

        items = driver.find_elements(By.CSS_SELECTOR, "ul.list_scafe > li")
        if not items:
            log(f"[search] '{keyword}' p={page}: 결과 없음, 종료")
            break

        new_raw_count = 0
        for it in items:
            try:
                title_el = it.find_element(By.CSS_SELECTOR, ".tit_list a.link_tit")
                date_el = it.find_element(By.CSS_SELECTOR, ".tit_list span.info_scafe")
                link_el = it.find_element(By.CSS_SELECTOR, "div.info_scafe a.link_url")
                cafe_el = it.find_element(By.CSS_SELECTOR, "div.info_scafe a.link_cafe")
            except Exception:
                continue

            raw_link = link_el.get_attribute("href").split("?")[0].rstrip("/")
            if raw_link in seen_raw_links:
                continue
            seen_raw_links.add(raw_link)
            new_raw_count += 1

            date_norm = normalize_search_date(date_el.text)
            if date_norm is None or date_norm < MIN_DATE or date_norm > MAX_DATE:
                continue

            results.append({
                "title": title_el.text.strip(),
                "link": raw_link,
                "date": date_norm,
                "cafe_name": cafe_el.text.strip(),
                "keyword": keyword,
            })
            if limit is not None and len(results) >= limit:
                break

        log(f"[search] '{keyword}' p={page}: 신규 {new_raw_count}건(원본), 범위내 누적 {len(results)}건")
        if new_raw_count == 0:
            log(f"[search] '{keyword}': 새 링크 없음(검색 결과 끝), 종료")
            break
        page += 1

    if limit is not None:
        results = results[:limit]
    for idx, r in enumerate(results, start=1):
        r["idx_in_keyword"] = idx
    return results


def collect_all(driver, keywords, limit_per_keyword):
    """키워드별 검색 후 링크 기준으로 dedup. 각 결과에 keyword_idx/keyword_total을 붙인다."""
    all_results = []
    seen_links = set()
    kw_total = len(keywords)
    for kw_idx, kw in enumerate(keywords, start=1):
        log(f"=== [{kw_idx}/{kw_total}] 키워드 검색 시작: '{kw}' (상한 {limit_per_keyword}) ===")
        kw_results = search_keyword(driver, kw, limit_per_keyword)
        new_count = 0
        for r in kw_results:
            r["keyword_idx"] = kw_idx
            r["keyword_total"] = kw_total
            if r["link"] in seen_links:
                continue
            seen_links.add(r["link"])
            all_results.append(r)
            new_count += 1
        log(f"=== [{kw_idx}/{kw_total}] '{kw}': 검색 {len(kw_results)}건, 신규(dedup 후) {new_count}건 ===")
    return all_results


def expand_more_content(driver):
    """
    본문 영역(#bbs_contents) 안의 '더보기'/'펼치기'/'전체보기' 버튼을 클릭해서
    접힌 본문을 펼친다. 댓글 쪽 '더보기'는 #bbs_contents 밖에 있어서 영향받지 않는다.
    """
    try:
        container = driver.find_element(By.ID, "bbs_contents")
    except Exception:
        return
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
    """
    BODY_CONTAINER_SELECTORS를 순서대로 시도해 후보를 모으고,
    (제거 전 기준) 텍스트가 가장 많이 잡히는 컨테이너를 채택한다.

    주의: 목록의 마지막 셀렉터(#bbs_contents)는 앞의 구체적인 셀렉터들을 모두
    포함하는 상위 래퍼라서, 단순히 "가장 텍스트가 많은 후보"로 비교하면 항상
    이 상위 래퍼가 이겨서 접근성 라벨("게시글 본문내용" 등) 같은 불필요한
    텍스트까지 같이 잡힌다. 그래서 구체적인 셀렉터들에서 먼저 후보를 찾고,
    그중 하나라도 매칭되면 그 안에서만 "가장 텍스트가 많은 것"을 고르고,
    전혀 매칭되는 게 없을 때만 최후 수단으로 #bbs_contents 전체를 쓴다.
    반환: (선택된 element 또는 None, 그 안의 img 태그 개수)
    """
    *specific_selectors, fallback_selector = BODY_CONTAINER_SELECTORS

    candidates = []
    seen_ids = set()
    for sel in specific_selectors:
        for el in soup.select(sel):
            if id(el) in seen_ids:
                continue
            seen_ids.add(id(el))
            candidates.append(el)

    if not candidates:
        candidates = soup.select(fallback_selector)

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
    """
    <br>은 줄바꿈으로, p/div/table/tr/td/blockquote/li 등 블록 태그는 끝에
    줄바꿈을 붙여서 문단 구조를 살린 채 텍스트를 뽑는다. (인라인 태그(b, span 등)는
    줄바꿈을 넣지 않아서 문장이 단어 단위로 쪼개지는 것을 방지)
    """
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


def fetch_post_detail(driver, url):
    """
    게시글 상세 페이지(iframe#down 내부)에서 제목/본문/댓글을 파싱한다.
    반환: dict 또는 접근불가/파싱실패 시 None.
    """
    driver.get(url)
    polite_sleep()

    iframes = driver.find_elements(By.TAG_NAME, "iframe")
    target_frame = None
    for fr in iframes:
        if fr.get_attribute("id") == "down" or fr.get_attribute("name") == "down":
            target_frame = fr
            break
    if target_frame is None:
        log(f"SKIP(권한없음/구조다름): {url}")
        return None

    driver.switch_to.frame(target_frame)
    try:
        expand_more_content(driver)

        frame_html = driver.page_source
        soup = BeautifulSoup(frame_html, "html.parser")

        title_el = soup.select_one("strong.tit_info span.article_title")
        body_el, img_count = pick_best_body_element(soup)

        has_gate_text = any(marker in frame_html for marker in ACCESS_DENIED_MARKERS)

        if has_gate_text:
            log(f"SKIP(권한없음): {url}")
            return None

        if title_el is None and body_el is None:
            # 권한 안내 문구는 없지만 게시글 컨테이너 자체를 못 찾은 경우
            # (삭제/이동/알 수 없는 구조) -> 접근불가로 취급
            log(f"SKIP(권한없음/컨테이너없음): {url}")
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

        # 제목은 파싱됐고 권한 문구도 없음 -> 본문이 비어 있어도 원래 짧은 글로 간주해 저장
        date_norm = None
        for span in soup.select("div.info_desc span.txt_item"):
            candidate = normalize_date(span.get_text(strip=True))
            if candidate:
                date_norm = candidate
                break

        comments = collect_comments(driver)

        return {
            "title": title,
            "body": body,
            "comments": comments,
            "date": date_norm,
        }
    finally:
        driver.switch_to.default_content()


def collect_comments(driver):
    """
    현재 switch_to.frame된 상태(iframe#down 내부)에서 댓글을 전부 수집한다.
    #comment-paging 의 '다음' 버튼이 비활성화될 때까지 페이지를 넘긴다.
    """
    comments = []
    seen_ids = set()
    max_pages = 200  # 안전장치

    for _ in range(max_pages):
        soup = BeautifulSoup(driver.page_source, "html.parser")
        for li in soup.select("ul.list_comment > li[id^='_cmt-']"):
            cid = li.get("id")
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            text_el = li.select_one(".desc_info span.original_comment")
            if text_el:
                comments.append(text_el.get_text(separator=" ", strip=True))

        try:
            next_btn = driver.find_element(By.CSS_SELECTOR, "#comment-paging a.btn_next")
        except Exception:
            break

        parent_li = next_btn.find_element(By.XPATH, "..")
        if "disabled" in parent_li.get_attribute("class"):
            break

        driver.execute_script("arguments[0].click();", next_btn)
        time.sleep(1.0)

    return comments


CSV_COLUMNS = ["제목", "본문", "댓글", "날짜", "링크", "매칭키워드", "관련성", "관련성_점수"]


def read_csv_header(csv_path):
    """기존 CSV의 헤더(첫 줄)를 읽어 리스트로 반환. 파일이 없거나 비어있으면 None."""
    if not os.path.exists(csv_path):
        return None
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        try:
            return next(reader)
        except StopIteration:
            return None


def backup_existing_csv(csv_path):
    """
    이어붙이기 전에 사고 대비용 백업을 만든다.
    파일명_backup_YYYYMMDD_HHMM.csv 형태로 같은 폴더에 복사본을 남기고,
    원본(csv_path)은 건드리지 않는다. 파일이 없으면 아무것도 하지 않는다.
    """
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
    """
    이어쓰기(append) 지원 CSV writer.
    파일이 없으면 새로 만들며 헤더를 쓰고, 있으면 그대로 이어붙인다.
    """
    is_new = not os.path.exists(csv_path)
    f = open(csv_path, "a", encoding="utf-8-sig", newline="")
    writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
    if is_new:
        writer.writeheader()
        f.flush()
    return f, writer


def run(keywords, limit_per_keyword, headless=False):
    kw_total = len(keywords)
    limit_label = limit_per_keyword if limit_per_keyword is not None else "무제한"
    if limit_per_keyword is not None:
        max_total = kw_total * limit_per_keyword
        est_low_min = max_total * EST_SEC_PER_POST_LOW / 60
        est_high_min = max_total * EST_SEC_PER_POST_HIGH / 60
        log(
            f"[예상] 키워드 {kw_total}개 x 상한 {limit_per_keyword} = 최대 {max_total}건. "
            f"건당 {EST_SEC_PER_POST_LOW}~{EST_SEC_PER_POST_HIGH}초 가정 시 "
            f"예상 소요 약 {est_low_min:.0f}~{est_high_min:.0f}분 "
            f"(실제 검색결과 수/스킵 비율에 따라 달라짐)"
        )
    else:
        log(
            f"[예상] 키워드 {kw_total}개, 상한 없음(최대한 많이 수집). "
            f"MIN_DATE~MAX_DATE({MIN_DATE}~{MAX_DATE}) 범위 내에서 검색 결과가 소진될 때까지 진행 "
            f"(건당 {EST_SEC_PER_POST_LOW}~{EST_SEC_PER_POST_HIGH}초 가정, 총 소요 시간은 사전에 알 수 없음)"
        )

    existing_header = read_csv_header(OUTPUT_CSV)
    if existing_header is not None and existing_header != CSV_COLUMNS:
        log(
            "[중단] 기존 CSV의 컬럼 구성이 현재 코드와 다릅니다. 이어붙이면 데이터가 깨지므로 실행을 중단합니다.\n"
            f"  기존 CSV 헤더: {existing_header}\n"
            f"  현재 코드 컬럼: {CSV_COLUMNS}\n"
            "  -> CSV_COLUMNS를 기존 헤더에 맞추거나, 기존 파일을 별도 이름으로 옮긴 뒤 다시 실행하세요."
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
        log(f"[resume] 이전에 권한없음으로 확인된 링크 {len(skipped_links)}건 확인, 재시도 건너뜀")

    csv_file, writer = open_csv_writer(OUTPUT_CSV)

    saved_count = 0
    relevance_false_count = 0
    permission_skip_count = 0
    already_saved_skip_count = 0

    driver = make_driver(headless=headless)
    try:
        search_results = collect_all(driver, keywords, limit_per_keyword)
        log(f"전체 dedup 후 URL 수: {len(search_results)}")

        pbar = tqdm(search_results, desc="상세 수집", unit="건")

        def update_postfix():
            pbar.set_postfix(
                저장=saved_count,
                관련성False=relevance_false_count,
                권한스킵=permission_skip_count,
                resume=already_saved_skip_count,
            )

        for item in pbar:
            link = item["link"]
            kw_idx = item.get("keyword_idx", "?")
            kw_tot = item.get("keyword_total", kw_total)
            pos = item.get("idx_in_keyword", "?")
            progress_prefix = f"[키워드 {kw_idx}/{kw_tot}] '{item['keyword']}' - {pos}/{limit_label}번째 글"

            if link in existing_links:
                already_saved_skip_count += 1
                log(f"{progress_prefix} SKIP(이미 저장됨): {link}")
                update_postfix()
                continue
            if link in skipped_links:
                already_saved_skip_count += 1
                log(f"{progress_prefix} SKIP(이전에 권한없음 확인됨): {link}")
                update_postfix()
                continue

            try:
                detail = fetch_post_detail(driver, link)
            except Exception as e:
                log(f"{progress_prefix} ERROR: {e}")
                continue

            if detail is None:
                permission_skip_count += 1
                append_skipped_link(SKIPPED_LINKS_PATH, link)
                update_postfix()
                continue

            date_final = detail["date"] or item["date"]
            relevant, score, matched_str = compute_relevance(detail["title"], detail["body"])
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
            writer.writerow(row)
            csv_file.flush()
            existing_links.add(link)
            saved_count += 1
            update_postfix()

            log(f"{progress_prefix} 저장 완료 (관련성={relevant}): {link}")

        pbar.close()
    finally:
        driver.quit()
        csv_file.close()

    log(
        "=== 종료 ===\n"
        f"  저장된 글 수: {saved_count}\n"
        f"  (관련성=False 포함, False 건수: {relevance_false_count})\n"
        f"  접근불가로 스킵한 글 수: {permission_skip_count}\n"
        f"  이미 처리되어 건너뜀(resume): {already_saved_skip_count}"
    )
    return {
        "saved": saved_count,
        "relevance_false": relevance_false_count,
        "permission_skip": permission_skip_count,
        "resume_skip": already_saved_skip_count,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT_PER_KEYWORD)
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()

    run(KEYWORDS, args.limit, headless=args.headless)
