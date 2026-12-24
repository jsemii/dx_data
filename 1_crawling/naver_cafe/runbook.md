# 네이버 카페 키워드 크롤러 — Runbook

## 목적
네이버 카페 통합검색에서 치매 돌봄/간병 관련 실사용자 경험 글을 수집해 CSV로 정리.

## 수집 기간
- 정렬: 최신순(`od=1`), 별도 하한 날짜 없음(치노사모 카페만 제외)
- 실행일: 2026-09-01, 1회 실행(키워드당 상한 100건으로 시험 실행)
- 최종 수집: **845건** (관련성 True 666 / False 179), 소요 약 77분

## 키워드 (15개)
치매 부모, 치매 가족, 치매 보호자, 치매 엄마, 치매 아빠, 치매 시어머니,
치매 시아버지, 치매 장모, 치매 돌봄, 치매 간병, 치매 요양, 요양원,
요양병원, 주간보호, 방문요양

## 방법
1. `login_setup.py`로 최초 1회 수동 로그인(자격증명 하드코딩 없음) →
   `chrome_profile/`에 세션 저장(이번 수집은 비로그인 상태로 진행, 필요 시
   로그인 후 `skipped_links.txt` 삭제하고 재실행 가능).
2. 통합검색(`section.cafe.naver.com/.../search/articles?q=&od=1&p=`)을
   페이지네이션하며 `div.ArticleItem` 목록에서 clubid(data-nlog-params)로
   카페를 식별, 링크는 `cafe.naver.com/{cafeid}/{articleid}`로 고정 조립.
3. 상세 페이지는 `iframe#cafe_main` 안에서 파싱(제목/본문/댓글).
4. 가입/권한 필요 글은 skip (제목·본문 컨테이너를 못 찾으면 접근불가로 판정).
5. 게시글 1건 확정될 때마다 즉시 CSV에 append + flush.

## 사용자가 특히 요청한 사항
- **제외 카페**: `cafe.naver.com/chinosamo`(치노사모, clubid 10309086) 글은
  상세 진입 없이 목록 단계에서 skip → 실제 **192건 제외** 확인
- **가입 필요 글은 절대 가입하지 않고 skip** (버튼/안내 문구가 없어도 본문
  컨테이너가 안 잡히면 접근불가로 간주) → 479건 스킵
- CSV 양식은 다음카페 프로젝트와 동일하게 고정: 제목,본문,댓글,날짜,링크,
  매칭키워드,관련성,관련성_점수
- **관련성 점수 3단 분기**(LOW_TH/HIGH_TH, 코드 상단 상수): 점수<LOW → 무관
  확실로 스킵(15건), LOW~HIGH → 애매하니 저장하되 관련성=False, HIGH 이상 →
  관련성=True. 치매군/돌봄군/맥락어 가점, 정치·광고 단어 감점 규칙은
  다음카페와 동일하게 적용.
- **파일명 고정 요청**: `NaverCafe.py`, `NaverCafe.csv`, `crawl_dev.ipynb`,
  `runbook.md`, `login_setup.py`
- 실시간 증분 저장 + 이어붙이기(resume, 헤더 불일치 시 중단, 실행 전 자동 백업)
- 진행률 로그 + tqdm 진행바, 50건마다 키워드별 중간 요약 출력
- 셀렉터는 추측 없이 실제 DOM 확인 후 확정(검색 목록/상세/댓글 모두 실측)

## 산출물
`NaverCafe.py`, `NaverCafe.csv`, `crawl_dev.ipynb`, `login_setup.py`,
`skipped_links.txt`, `crawl.log`

## 2차 재작업 (2026-09-02, NaverCafeNew.csv)

1차 수집(최신순) 결과가 정확도가 낮다는 피드백으로 재작업:
- **정렬을 최신순(`od=1`) → 정확도순(od 파라미터 생략)으로 변경.** 정확도순은
  날짜가 정렬 기준이 아니어서(실측: 날짜가 뒤섞여 나옴) "오래된 글 나오면
  중단" 최적화를 못 쓰고, 대신 **MIN_DATE(20180101)~MAX_DATE(20260901) 범위
  밖 글은 건너뛰되 페이지네이션은 계속 진행**. 종료는 새 링크가 안 나오는
  페이지가 2번 연속일 때(제외/범위밖 여부와 무관하게 "새로 본 링크 수"로 판단
  — 치노사모만 있는 페이지에서 조기 종료되던 기존 버그도 같이 수정).
- 출력 경로를 `naver_cafe_crawler/naver/NaverCafeNew.csv`로 분리(폴더 없으면
  자동 생성). 기존 `NaverCafe.csv`는 그대로 보존.
- **실행 역할 분담**: Claude는 코드 작성 + `--dry-run` 검증(최대 50건, CSV
  미저장, 콘솔 샘플 출력만)까지만 담당. 실제 전체 수집은 사용자가 PowerShell로
  직접 실행. `--dry-run`은 CSV/`skipped_links.txt`를 전혀 건드리지 않음(실측
  확인: mtime 불변) — collect_all에 `stop_at_total`을 넘겨 목표 건수 도달 시
  나머지 키워드 검색 자체를 생략하도록 구현해 검증 시간을 절약.
- 실제 검증(50건, '치매 부모' 키워드만으로 도달): 가상 저장 31건(전부
  관련성=True), 접근불가 19건, 제외카페(치노사모) 5건, 관련성=False/무관스킵
  0건.

### 실행법 (2차)
```
# 검증 (Claude 담당, 이미 완료)
python NaverCafe.py --dry-run --headless

# 실제 전체 수집 (사용자 직접 실행)
cd 1_crawling/naver_cafe
python NaverCafe.py --headless
```
