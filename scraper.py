import io
import os
import re
import json
import urllib.parse
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

LH_API_KEY = os.environ["LH_API_KEY"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_PAGE_ID = os.environ.get("NOTION_PAGE_ID", "42d92df2210c800ca3a5d6ae4554bcc4").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

DB_TITLE = "LH·SH 행복주택 청약 공고"
HISTORY_FILE = "notified.json"
KEYWORDS = ["행복주택", "청년", "대학생", "안심주택", "역세권", "경쟁률", "서류제출"]
TARGET_REGIONS = ["11", "28"]  # 11: 서울, 28: 인천

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}


def normalize_title(title):
    """공백·특수기호 차이로 인한 동일 공고 중복 등록 방지용 정규화"""
    return re.sub(r"\s+", "", str(title)).strip()


def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(history)), f, ensure_ascii=False, indent=2)


def get_or_create_database():
    children_url = f"https://api.notion.com/v1/blocks/{NOTION_PAGE_ID}/children"
    res = requests.get(children_url, headers=NOTION_HEADERS, timeout=15)
    if not res.ok:
        raise RuntimeError(f"노션 페이지 접근 실패 ({res.status_code}): {res.text}")

    for block in res.json().get("results", []):
        if (
            block.get("type") == "child_database"
            and block.get("child_database", {}).get("title") == DB_TITLE
        ):
            return block["id"]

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
        raise RuntimeError(f"노션 DB 생성 실패 ({create_res.status_code}): {create_res.text}")
    return create_res.json()["id"]


def fetch_existing_notion_records(db_id):
    """노션 DB에 이미 등록된 링크와 공고명을 조회해 중복 방지 세트 반환"""
    query_url = f"https://api.notion.com/v1/databases/{db_id}/query"
    existing_urls = set()
    existing_titles = set()
    has_more = True
    next_cursor = None

    while has_more:
        payload = {"page_size": 100}
        if next_cursor:
            payload["start_cursor"] = next_cursor
        res = requests.post(query_url, headers=NOTION_HEADERS, json=payload, timeout=15)
        if not res.ok:
            print(f"[노션 기존 목록 조회 경고] ({res.status_code}): {res.text[:150]}")
            break

        data = res.json()
        for page in data.get("results", []):
            props = page.get("properties", {})
            url_val = props.get("링크", {}).get("url")
            if url_val:
                existing_urls.add(url_val.strip())

            title_arr = props.get("공고명", {}).get("title", [])
            raw_title = "".join(t.get("plain_text", "") for t in title_arr)
            if raw_title:
                existing_titles.add(normalize_title(raw_title))

        has_more = data.get("has_more", False)
        next_cursor = data.get("next_cursor")

    print(f"[중복 체크] 노션 기존 공고 {len(existing_urls)}건 확인 완료")
    return existing_urls, existing_titles


def fetch_lh_pdf_bytes(item, dtl_url):
    """LH 상세정보 Open API에서 팜플렛을 제외하고 실제 모집공고문 PDF를 우선 다운로드"""
    detail_api = "https://apis.data.go.kr/B552555/lhLeaseNoticeDtlInfo1/getLeaseNoticeDtlInfo1"
    decoded_key = urllib.parse.unquote(LH_API_KEY)
    pan_id = item.get("PAN_ID", "")

    candidate_codes = []
    for code in [item.get("SPL_INF_TP_CD"), "063", "061", "060", "062"]:
        if code and code not in candidate_codes:
            candidate_codes.append(code)

    ahfl_list = []
    for spl_code in candidate_codes:
        params = {
            "serviceKey": decoded_key,
            "SPL_INF_TP_CD": spl_code,
            "CCR_CNNT_SYS_DS_CD": item.get("CCR_CNNT_SYS_DS_CD") or "03",
            "PAN_ID": pan_id,
            "UPP_AIS_TP_CD": item.get("UPP_AIS_TP_CD") or "06",
            "AIS_TP_CD": item.get("AIS_TP_CD") or "10",
        }
        try:
            res = requests.get(detail_api, params=params, timeout=15)
            data = res.json()
            if isinstance(data, list):
                for block in data:
                    if isinstance(block, dict) and block.get("dsAhflInfo"):
                        ahfl_list = block["dsAhflInfo"]
                        break
            if ahfl_list:
                print(f"[LH 상세 API] PAN_ID={pan_id}, code={spl_code} -> 첨부파일 {len(ahfl_list)}건 발견")
                break
        except Exception as e:
            print(f"[LH 상세 API 오류] PAN_ID={pan_id}, code={spl_code}: {e}")

    if not ahfl_list:
        print(f"[LH PDF 없음] PAN_ID={pan_id} 첨부파일 목록이 비어있음")
        return None

    pdf_candidates = []
    for f in ahfl_list:
        file_name = str(f.get("CMN_AHFL_NM", ""))
        file_type = str(f.get("SL_PAN_AHFL_DS_CD_NM", ""))
        raw_url = str(f.get("AHFL_URL", "")).strip()
        if not raw_url:
            continue

        full_file_url = urllib.parse.urljoin("https://apply.lh.or.kr", raw_url)
        is_pdf = ".pdf" in file_name.lower() or "pdf" in file_type.lower()
        is_notice = "공고" in file_name or "공고" in file_type
        is_pamphlet = any(w in file_name for w in ["팜플렛", "팸플릿", "리플릿", "카탈로그"])

        if is_pdf and is_notice and not is_pamphlet:
            priority = 0
        elif is_pdf and not is_pamphlet:
            priority = 1
        elif is_pdf:
            priority = 2
        else:
            continue
        pdf_candidates.append((priority, file_name, full_file_url))

    pdf_candidates.sort(key=lambda x: x[0])

    session = requests.Session()
    session.headers.update(HTTP_HEADERS)
    try:
        session.get(dtl_url, timeout=15)
    except Exception:
        pass

    for _, file_name, file_url in pdf_candidates:
        try:
            file_res = session.get(file_url, headers={"Referer": dtl_url}, timeout=25)
            if file_res.ok and b"%PDF" in file_res.content[:1024]:
                print(f"[LH PDF 다운로드 성공] {file_name} ({len(file_res.content)} bytes)")
                return file_res.content
            print(f"[LH PDF 응답 비정상] {file_name}: status={file_res.status_code}")
        except Exception as e:
            print(f"[LH PDF 다운로드 예외] {file_name}: {e}")

    return None


def download_sh_pdf_bytes(page_url):
    try:
        session = requests.Session()
        session.headers.update(HTTP_HEADERS)
        res = session.get(page_url, timeout=15)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        for a in soup.select("a"):
            text = a.get_text(" ", strip=True)
            href = a.get("href", "")
            if (".pdf" in text.lower() or ".pdf" in href.lower()) and href and not href.startswith(("#", "javascript")):
                file_url = urllib.parse.urljoin(page_url, href)
                file_res = session.get(file_url, headers={"Referer": page_url}, timeout=25)
                if file_res.ok and b"%PDF" in file_res.content[:1024]:
                    print(f"[SH PDF 다운로드 성공] {text}")
                    return file_res.content
    except Exception as e:
        print(f"[SH PDF 다운로드 건너뜀] {page_url}: {e}")
    return None


def summarize_pdf(pdf_bytes):
    if not pdf_bytes:
        return None
    if not GEMINI_API_KEY:
        print("[요약 건너뜀] GEMINI_API_KEY 미설정")
        return None

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        extracted_pages = []
        for page in reader.pages[:22]:
            txt = page.extract_text()
            if txt:
                extracted_pages.append(txt)

        full_text = "\n".join(extracted_pages)[:35000]
        if len(full_text.strip()) < 200:
            print("[요약 건너뜀] 추출된 텍스트 부족")
            return None

        prompt = (
            "다음은 공공임대주택 입주자 모집공고문 PDF 텍스트이다.\n"
            "지원자 조건은 [대학생 계층 또는 청년 계층 / 서울·인천 거주 / 1순위]이다.\n"
            "인사말 없이 아래 4가지 항목만 핵심 위주로 간결하게 정리하라.\n"
            "각 항목 제목은 반드시 '### 1. ...' 형식으로 작성하고, 세부 내용은 '- **항목:** 내용' 형식으로 작성하라.\n\n"
            "### 1. 지원 가능 여부 및 모집 인원 (대학생·청년 계층 포함 여부, 주택형별 모집호수)\n"
            "### 2. 핵심 일정 (청약접수, 서류대상자 발표, 서류제출, 최종발표)\n"
            "### 3. 단지 위치 및 임대조건 (보증금 / 월임대료 기본 및 최대전환 조건)\n"
            "### 4. 필수 주의사항 (중복신청 제한, 청약통장 필요 여부, 특이사항)\n\n"
            f"[공고문 본문]\n{full_text}"
        )

        api_url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
        )
        res = requests.post(
            api_url,
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=40,
        )
        if not res.ok:
            print(f"[Gemini API 오류] ({res.status_code}): {res.text[:200]}")
            return None

        data = res.json()
        summary = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        print("[Gemini 요약 완료]")
        return summary
    except Exception as e:
        print(f"[PDF 요약 실패]: {e}")
        return None


def parse_rich_text(text):
    """**굵게** 마크다운을 노션 rich_text(bold 속성) 배열로 변환"""
    parts = re.split(r"(\*\*.*?\*\*)", text)
    rich_text = []
    for part in parts:
        if not part:
            continue
        is_bold = part.startswith("**") and part.endswith("**") and len(part) > 4
        content = part[2:-2] if is_bold else part
        for i in range(0, len(content), 1900):
            item = {"type": "text", "text": {"content": content[i : i + 1900]}}
            if is_bold:
                item["annotations"] = {"bold": True}
            rich_text.append(item)
    return rich_text or [{"type": "text", "text": {"content": ""}}]


def build_notion_children(summary_text, url):
    """마크다운 요약을 노션 네이티브 블록(소제목, 구분선, 글머리 기호, 볼드)으로 변환"""
    children = [
        {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": "📌"},
                "rich_text": [
                    {
                        "type": "text",
                        "text": {"content": "원문 공고 페이지 바로가기", "link": {"url": url}},
                    }
                ],
            },
        }
    ]

    if not summary_text:
        children.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {
                                "content": "※ PDF 공고문이 첨부되지 않았거나 자동 추출 대상이 아닌 공고입니다. 위 링크에서 원문을 확인하세요."
                            },
                        }
                    ]
                },
            }
        )
        return children

    children.append(
        {
            "object": "block",
            "type": "heading_2",
            "heading_2": {
                "rich_text": [{"type": "text", "text": {"content": "🤖 AI 공고문 핵심 요약 (대학생·청년 1순위 기준)"}}]
            },
        }
    )

    for line in summary_text.splitlines():
        clean_line = line.strip()
        if not clean_line:
            continue

        # 1. 구분선 (---, ***, ___)
        if clean_line in ("---", "***", "___"):
            children.append({"object": "block", "type": "divider", "divider": {}})
            continue

        # 2. 마크다운 헤딩 (### 또는 ##) 및 번호 소제목 (**1. ...**)
        sec_match = re.match(r"^(?:#{2,3}\s+|\*{0,2})([1-4]\.\s+.+?)\*{0,2}$", clean_line)
        if clean_line.startswith("### ") or sec_match:
            heading_text = sec_match.group(1) if sec_match else clean_line[4:].replace("**", "")
            children.append(
                {
                    "object": "block",
                    "type": "heading_3",
                    "heading_3": {"rich_text": parse_rich_text(heading_text)},
                }
            )
            continue

        if clean_line.startswith("## "):
            heading_text = clean_line[3:].replace("**", "")
            children.append(
                {
                    "object": "block",
                    "type": "heading_2",
                    "heading_2": {"rich_text": parse_rich_text(heading_text)},
                }
            )
            continue

        # 3. 글머리 기호 목록 (-, *, •)
        bullet_match = re.match(r"^[-*•]\s+(.*)$", clean_line)
        if bullet_match:
            children.append(
                {
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": parse_rich_text(bullet_match.group(1))},
                }
            )
            continue

        # 4. 일반 문단 (인라인 **볼드** 유지)
        children.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": parse_rich_text(clean_line)},
            }
        )

    return children[:100]


def parse_iso_date(raw_text):
    if not raw_text:
        return None
    match = re.search(r"(20\d{2})[.\-/]?(\d{2})[.\-/]?(\d{2})", str(raw_text))
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def upload_to_notion(db_id, source, title, region, raw_end_date, url, summary_text):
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
        "children": build_notion_children(summary_text, url),
    }

    res = requests.post(api_url, headers=NOTION_HEADERS, json=payload, timeout=20)
    if not res.ok:
        raise RuntimeError(f"Notion 업로드 오류 ({res.status_code}): {res.text}")


def notify_all(db_id, source, title, region, start_dt, end_dt, url, pdf_bytes):
    summary_text = summarize_pdf(pdf_bytes)
    upload_to_notion(db_id, source, title, region, end_dt, url, summary_text)

    if DISCORD_WEBHOOK_URL:
        period = f"{start_dt} ~ {end_dt}" if start_dt != "-" else end_dt
        content = (
            f"🏠 **[{source}] 새 공고 노션 등록 완료**\n"
            f"**{title}**\n"
            f"• 지역: {region} | 일정: {period}\n"
            f"• 링크: {url}"
        )
        if summary_text:
            content += f"\n\n{summary_text[:1400]}"
        requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, timeout=10)


def is_duplicate(notice_id, title, url, history, existing_urls, existing_titles):
    norm_t = normalize_title(title)
    if notice_id in history:
        return True
    if url.strip() in existing_urls or norm_t in existing_titles:
        print(f"[중복 건너뜀 - 노션 기존 존재] {title}")
        history.add(notice_id)
        return True
    return False


def fetch_lh_notices(db_id, history, existing_urls, existing_titles):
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
                    dtl_url = item.get("DTL_URL", "https://apply.lh.or.kr").strip()

                    if not any(kw in title for kw in KEYWORDS):
                        continue
                    if is_duplicate(notice_id, title, dtl_url, history, existing_urls, existing_titles):
                        continue

                    region = item.get("CNP_CD_NM", "수도권")
                    start_dt = item.get("PAN_NT_ST_DT", "-")
                    end_dt = item.get("CLSG_DT", "-")
                    pdf_bytes = fetch_lh_pdf_bytes(item, dtl_url)

                    notify_all(db_id, "LH", title, region, start_dt, end_dt, dtl_url, pdf_bytes)
                    history.add(notice_id)
                    existing_urls.add(dtl_url)
                    existing_titles.add(normalize_title(title))
                    new_count += 1
            except Exception as e:
                print(f"[LH 조회 오류] region={cnp_cd}, status={status}: {e}")

    return new_count


def fetch_sh_notices(db_id, history, existing_urls, existing_titles):
    list_url = "https://housing.seoul.go.kr/site/main/sh/publicLease/list"
    new_count = 0

    try:
        res = requests.get(list_url, headers=HTTP_HEADERS, timeout=15)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        for row in soup.select("table tbody tr"):
            link_tag = row.select_one("td a")
            if not link_tag:
                continue

            title = link_tag.get_text(strip=True)
            href = link_tag.get("href", "")
            full_url = urllib.parse.urljoin(list_url, href).strip()
            notice_id = f"SH_{href}"

            if not any(kw in title for kw in KEYWORDS):
                continue
            if is_duplicate(notice_id, title, full_url, history, existing_urls, existing_titles):
                continue

            cols = [td.get_text(strip=True) for td in row.select("td")]
            raw_date = cols[-2] if len(cols) >= 3 else "-"
            pdf_bytes = download_sh_pdf_bytes(full_url)

            notify_all(db_id, "SH", title, "서울특별시", "-", raw_date, full_url, pdf_bytes)
            history.add(notice_id)
            existing_urls.add(full_url)
            existing_titles.add(normalize_title(title))
            new_count += 1
    except Exception as e:
        print(f"[SH 크롤링 오류]: {e}")

    return new_count


if __name__ == "__main__":
    db_id = get_or_create_database()
    history = load_history()
    existing_urls, existing_titles = fetch_existing_notion_records(db_id)

    lh_new = fetch_lh_notices(db_id, history, existing_urls, existing_titles)
    sh_new = fetch_sh_notices(db_id, history, existing_urls, existing_titles)
    save_history(history)
    print(f"완료 - LH 신규 {lh_new}건, SH 신규 {sh_new}건 노션 업로드 완료")

# END OF FILE
