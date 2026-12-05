import os
import re
import json
import urllib.parse
import requests
from bs4 import BeautifulSoup

LH_API_KEY = os.environ["LH_API_KEY"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_PAGE_ID = os.environ.get("NOTION_PAGE_ID", "42d92df2210c800ca3a5d6ae4554bcc4").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

DB_TITLE = "LH·SH 행복주택 청약 공고"
HISTORY_FILE = "notified.json"
KEYWORDS = ["행복주택", "청년", "대학생", "안심주택", "역세권", "경쟁률", "서류제출"]
TARGET_REGIONS = ["11", "28"]  # 11: 서울, 28: 인천

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}


def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(history)), f, ensure_ascii=False, indent=2)


def get_or_create_database():
    """지정된 노션 페이지에 DB가 없으면 자동으로 생성하고, 있으면 ID를 반환"""
    children_url = f"https://api.notion.com/v1/blocks/{NOTION_PAGE_ID}/children"
    res = requests.get(children_url, headers=NOTION_HEADERS, timeout=15)
    if not res.ok:
        raise RuntimeError(
            f"노션 페이지 접근 실패 ({res.status_code}): 페이지 우측 상단 '••• -> 연결'에서 API 통합을 추가했는지 확인하세요.\n{res.text}"
        )

    for block in res.json().get("results", []):
        if (
            block.get("type") == "child_database"
            and block.get("child_database", {}).get("title") == DB_TITLE
        ):
            return block["id"]

    # DB가 없으면 6개 속성을 갖춘 인라인 데이터베이스 자동 생성
    create_url = "https://api.notion.com/v1/databases"
    payload = {
        "parent": {"type": "page_id", "page_id": NOTION_PAGE_ID},
        "title": [{"type": "text", "text": {"content": DB_TITLE}}],
        "is_inline": True,
        "properties": {
            "공고명": {"title": {}},
            "기관": {"select": {}},
            "지역": {"select": {}},
            "접수마감일": {"date": {}},
            "상태": {"select": {}},
            "링크": {"url": {}},
        },
    }
    create_res = requests.post(create_url, headers=NOTION_HEADERS, json=payload, timeout=15)
    if not create_res.ok:
        raise RuntimeError(f"노션 DB 자동 생성 실패 ({create_res.status_code}): {create_res.text}")

    print("노션 데이터베이스 자동 생성 완료")
    return create_res.json()["id"]


def parse_iso_date(raw_text):
    if not raw_text:
        return None
    match = re.search(r"(20\d{2})[.\-/]?(\d{2})[.\-/]?(\d{2})", str(raw_text))
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def upload_to_notion(db_id, source, title, region, raw_end_date, url):
    api_url = "https://api.notion.com/v1/pages"
    properties = {
        "공고명": {"title": [{"text": {"content": title}}]},
        "기관": {"select": {"name": source}},
        "지역": {"select": {"name": region}},
        "상태": {"select": {"name": "검토전"}},
        "링크": {"url": url},
    }

    iso_date = parse_iso_date(raw_end_date)
    if iso_date:
        properties["접수마감일"] = {"date": {"start": iso_date}}

    payload = {
        "parent": {"database_id": db_id},
        "properties": properties,
    }

    res = requests.post(api_url, headers=NOTION_HEADERS, json=payload, timeout=15)
    if not res.ok:
        raise RuntimeError(f"Notion 업로드 오류 ({res.status_code}): {res.text}")


def send_discord(source, title, region, period, url):
    if not DISCORD_WEBHOOK_URL:
        return
    content = (
        f"🏠 **[{source}] 새 공고 노션 등록 완료**\n"
        f"**{title}**\n"
        f"• 지역: {region} | 일정: {period}\n"
        f"• 링크: {url}"
    )
    requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, timeout=10)


def notify_all(db_id, source, title, region, start_dt, end_dt, url):
    upload_to_notion(db_id, source, title, region, end_dt, url)
    period = f"{start_dt} ~ {end_dt}" if start_dt != "-" else end_dt
    send_discord(source, title, region, period, url)


def fetch_lh_notices(db_id, history):
    url = "https://apis.data.go.kr/B552555/lhLeaseNoticeInfo1/lhLeaseNoticeInfo1"
    decoded_key = urllib.parse.unquote(LH_API_KEY)
    new_count = 0

    for cnp_cd in TARGET_REGIONS:
        for status in ["공고중", "접수중"]:
            params = {
                "serviceKey": decoded_key,
                "PG_SZ": "50",
                "PAGE": "1",
                "UPP_AIS_TP_CD": "06",
                "CNP_CD": cnp_cd,
                "PAN_SS": status,
            }
            try:
                res = requests.get(url, params=params, timeout=15)
                data = res.json()
                items = data[1].get("dsList", []) if isinstance(data, list) and len(data) > 1 else []

                for item in items:
                    notice_id = f"LH_{item.get('PAN_ID')}"
                    title = item.get("PAN_NM", "")
                    if notice_id in history or not any(kw in title for kw in KEYWORDS):
                        continue

                    region = item.get("CNP_CD_NM", "수도권")
                    start_dt = item.get("PAN_NT_ST_DT", "-")
                    end_dt = item.get("CLSG_DT", "-")
                    dtl_url = item.get("DTL_URL", "https://apply.lh.or.kr")

                    notify_all(db_id, "LH", title, region, start_dt, end_dt, dtl_url)
                    history.add(notice_id)
                    new_count += 1
            except Exception as e:
                print(f"[LH 조회 오류] region={cnp_cd}, status={status}: {e}")

    return new_count


def fetch_sh_notices(db_id, history):
    list_url = "https://housing.seoul.go.kr/site/main/sh/publicLease/list"
    headers = {"User-Agent": "Mozilla/5.0"}
    new_count = 0

    try:
        res = requests.get(list_url, headers=headers, timeout=15)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        for row in soup.select("table tbody tr"):
            link_tag = row.select_one("td a")
            if not link_tag:
                continue

            title = link_tag.get_text(strip=True)
            href = link_tag.get("href", "")
            full_url = urllib.parse.urljoin(list_url, href)
            notice_id = f"SH_{href}"

            if notice_id in history or not any(kw in title for kw in KEYWORDS):
                continue

            cols = [td.get_text(strip=True) for td in row.select("td")]
            raw_date = cols[-2] if len(cols) >= 3 else "-"

            notify_all(db_id, "SH", title, "서울특별시", "-", raw_date, full_url)
            history.add(notice_id)
            new_count += 1
    except Exception as e:
        print(f"[SH 크롤링 오류]: {e}")

    return new_count


if __name__ == "__main__":
    db_id = get_or_create_database()
    history = load_history()
    lh_new = fetch_lh_notices(db_id, history)
    sh_new = fetch_sh_notices(db_id, history)
    save_history(history)
    print(f"완료 - LH 신규 {lh_new}건, SH 신규 {sh_new}건 노션 업로드 완료")