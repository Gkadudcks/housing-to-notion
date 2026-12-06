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

DB_TITLE = "LH·SH·iH 행복주택 청약 공고"
HISTORY_FILE = "notified.json"
KEYWORDS = ["행복주택", "청년", "대학생", "안심주택", "역세권", "경쟁률", "서류제출"]
TARGET_REGIONS = ["11", "28"]  # 11: 서울, 28: 인천

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}

SECTION_STYLES = {
    "1": ("🎯", "blue_background", "1. 지원 가능 여부 및 모집 인원"),
    "2": ("📅", "green_background", "2. 핵심 일정"),
    "3": ("💰", "yellow_background", "3. 단지 위치 및 임대조건"),
    "4": ("⚠️", "red_background", "4. 필수 주의사항"),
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


def find_database_in_page(block_id, depth=0):
    """사용자가 꾸민 메인 페이지는 건드리지 않고 기존 인라인 DB만 탐색"""
    if depth > 3:
        return None

    children_url = f"https://api.notion.com/v1/blocks/{block_id}/children?page_size=100"
    res = requests.get(children_url, headers=NOTION_HEADERS, timeout=15)
    if not res.ok:
        if depth == 0:
            raise RuntimeError(f"노션 페이지 접근 실패 ({res.status_code}): {res.text}")
        return None

    blocks = res.json().get("results", [])
    for block in blocks:
        if block.get("type") == "child_database":
            return block["id"]

    for block in blocks:
        if block.get("has_children") and block.get("type") in (
            "column_list",
            "column",
            "callout",
            "toggle",
            "synced_block",
        ):
            found = find_database_in_page(block["id"], depth + 1)
            if found:
                return found

    return None


def get_or_create_database():
    existing_db_id = find_database_in_page(NOTION_PAGE_ID)
    if existing_db_id:
        return existing_db_id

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
            "링크": {"url": {}},
        },
    }
    create_res = requests.post(create_url, headers=NOTION_HEADERS, json=payload, timeout=15)
    if not create_res.ok:
        raise RuntimeError(f"노션 DB 생성 실패 ({create_res.status_code}): {create_res.text}")
    return create_res.json()["id"]


def inspect_database_schema(db_id):
    """현재 노션 DB의 실제 컬럼 구성을 조회해 삭제/변경된 열이 있어도 유연하게 매핑"""
    res = requests.get(f"https://api.notion.com/v1/databases/{db_id}", headers=NOTION_HEADERS, timeout=15)
    if not res.ok:
        raise RuntimeError(f"노션 DB 스키마 조회 실패 ({res.status_code}): {res.text}")

    data = res.json()
    props = data.get("properties", {})
    col_info = ", ".join(f"{k}({v.get('type')})" for k, v in props.items())
    print(f"[노션 DB 연결 완료] 컬럼: {col_info}")
    return props


def fetch_existing_notion_records(db_id, schema):
    """노션 DB에 이미 등록된 링크와 공고명을 조회해 중복 방지 세트 반환"""
    title_col = next((k for k, v in schema.items() if v.get("type") == "title"), "공고명")
    url_col = next((k for k, v in schema.items() if v.get("type") == "url"), "링크")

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
            url_val = props.get(url_col, {}).get("url")
            if url_val:
                existing_urls.add(url_val.strip())

            title_arr = props.get(title_col, {}).get("title", [])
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


RENT_KEYWORDS = ("임대보증금", "월임대료", "임대조건")


def _clean_cell(cell):
    if cell is None:
        return ""
    return re.sub(r"\s+", " ", str(cell)).strip()


def extract_rent_tables(pdf_bytes, max_pages=15):
    """임대조건 표를 행/열 구조 그대로 추출한다.

    pypdf의 extract_text()는 표의 열 순서를 뒤섞어서 '계약금'을 '월임대료'로 읽는 등
    금액이 엉뚱하게 매칭되는 문제가 있어, 임대조건 표만 pdfplumber로 따로 뽑는다.
    """
    try:
        import pdfplumber
    except ImportError:
        print("[임대조건 표 추출 건너뜀] pdfplumber 미설치")
        return ""

    blocks = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page_no, page in enumerate(pdf.pages[:max_pages], start=1):
                page_text = page.extract_text() or ""
                if not any(k in page_text for k in RENT_KEYWORDS):
                    continue

                for table in page.extract_tables():
                    rows = [[_clean_cell(c) for c in row] for row in table if row]
                    flat = " ".join(" ".join(r) for r in rows)
                    if not any(k in flat for k in ("보증금", "임대료")):
                        continue

                    # 표 바로 위에 있는 단지명(예: '■ 가좌 행복주택')을 찾아 표 제목으로 붙인다
                    title_hits = re.findall(r"■\s*([^\n■]+)", page_text)
                    title = " / ".join(t.strip() for t in title_hits) or f"{page_no}페이지 표"
                    lines = [f"[표: {title} (p.{page_no})]"]
                    lines += [" | ".join(r) for r in rows]
                    blocks.append("\n".join(lines))
    except Exception as e:
        print(f"[임대조건 표 추출 실패]: {e}")
        return ""

    result = "\n\n".join(blocks)[:12000]
    print(f"[임대조건 표 추출] {len(blocks)}개 표")
    return result


def _parse_won(num_text):
    try:
        return int(num_text.replace(",", ""))
    except ValueError:
        return None


def validate_rent_section(summary):
    """3번(임대조건) 항목에서 '월 OOO원' 값이 상식 범위를 벗어나면 경고 줄을 붙인다.

    행복주택 월임대료는 보통 수만~수십만 원이므로, 1만원 미만이나 200만원 초과면
    표의 다른 열(계약금·잔금 등)을 잘못 읽었을 가능성이 높다.
    """
    lines = summary.splitlines()
    in_sec3 = False
    suspicious = False

    for line in lines:
        if re.match(r"^(?:#{1,3}\s*|\*{0,2})3\.", line.strip()):
            in_sec3 = True
            continue
        if in_sec3 and re.match(r"^(?:#{1,3}\s*|\*{0,2})4\.", line.strip()):
            break
        if not in_sec3:
            continue
        for m in re.finditer(r"월\s*(?:임대료)?\s*:?\s*([\d,]+)\s*원", line):
            won = _parse_won(m.group(1))
            if won is not None and not (10_000 <= won <= 2_000_000):
                suspicious = True

    if not suspicious:
        return summary

    print("[임대조건 검증] 월임대료 값이 비정상 범위 → 경고 추가")
    warning = "- **⚠️ 확인 필요:** 자동 추출한 임대료 값이 비정상적이에요. 반드시 원문 공고문의 임대조건 표를 확인하세요."
    out, inserted = [], False
    for line in lines:
        out.append(line)
        if not inserted and re.match(r"^(?:#{1,3}\s*|\*{0,2})3\.", line.strip()):
            out.append(warning)
            inserted = True
    return "\n".join(out)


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

        full_text = "\n".join(extracted_pages)[:30000]
        if len(full_text.strip()) < 200:
            print("[요약 건너뜀] 추출된 텍스트 부족")
            return None

        rent_tables = extract_rent_tables(pdf_bytes)
        rent_block = (
            f"[임대조건 표 - 셀 단위로 정확히 추출한 데이터, 금액은 반드시 여기서만 가져올 것]\n{rent_tables}\n\n"
            if rent_tables
            else ""
        )

        prompt = (
            "다음은 공공임대주택 입주자 모집공고문 PDF 텍스트이다.\n"
            "지원자 조건은 [대학생 계층 또는 청년 계층 / 서울·인천 거주 / 1순위]이다.\n"
            "인사말이나 구분선(---) 없이 아래 4가지 항목만 핵심 위주로 간결하게 정리하라.\n"
            "각 항목 제목은 반드시 '### 1. ...' 형식으로 작성하고, 세부 내용은 '- **항목:** 내용' 형식으로 작성하라.\n\n"
            "### 1. 지원 가능 여부 및 모집 인원 (대학생·청년 계층 포함 여부, 단지별·주택형별 모집호수)\n"
            "### 2. 핵심 일정 (청약접수, 서류대상자 발표, 서류제출, 최종발표)\n"
            "### 3. 단지 위치 및 임대조건 (단지별·주택형별 보증금 / 월임대료, 기본 및 최대전환 조건)\n"
            "### 4. 필수 주의사항 (중복신청 제한, 청약통장 필요 여부, 특이사항)\n\n"
            "[임대조건·모집호수 작성 규칙 - 반드시 지킬 것]\n"
            "1. 금액과 호수는 [임대조건 표]의 값만 사용한다. 본문 텍스트의 숫자는 열 순서가 섞여 있으므로 금액 근거로 쓰지 않는다.\n"
            "2. 임대보증금은 '계'(합계) 열의 값이다. '계약금'·'잔금' 열은 보증금을 나눠 내는 금액이므로 절대 보증금이나 월임대료로 쓰지 않는다.\n"
            "3. 월임대료는 '월임대료(원)' 열의 값이며 단위는 원이다. 보증금 단위가 '천원'이면 만원으로 환산해 함께 적는다. (예: 37,400천원 → 3,740만원)\n"
            "4. 최대전환 조건은 두 가지다: 보증금을 최대로 올리고 월임대료를 낮추는 경우, 보증금을 최대로 낮추고 월임대료를 올리는 경우. 둘 다 적는다.\n"
            "5. 모집호수는 '모집 예비자수'(금회 공급) 열을 쓴다. '건설호수'와 혼동하지 않는다.\n"
            "6. 단지가 여러 개면 단지별로 나눠 적는다. 대학생·청년 계층 행은 빠짐없이 적고, 그 외 계층은 한 줄로 요약한다.\n"
            "7. 표에서 확인할 수 없는 값은 추측하지 말고 '공고문 확인'이라고 적는다.\n"
            "8. 임대조건 한 줄 형식: '- **[단지] 주택형(계층):** 보증금 3,740만원 / 월 155,830원 (최대전환: 5,540만원 / 월 65,830원 또는 640만원 / 월 246,240원)'\n\n"
            f"{rent_block}"
            f"[공고문 본문]\n{full_text}"
        )

        api_url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
        )
        res = requests.post(
            api_url,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0},
            },
            timeout=60,
        )
        if not res.ok:
            print(f"[Gemini API 오류] ({res.status_code}): {res.text[:200]}")
            return None

        data = res.json()
        summary = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        summary = validate_rent_section(summary)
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


def make_bullet_block(text):
    clean = re.sub(r"^[-*•]\s+", "", text.strip())
    return {
        "object": "block",
        "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": parse_rich_text(clean)},
    }


def make_todo_block(text):
    return {
        "object": "block",
        "type": "to_do",
        "to_do": {
            "rich_text": [{"type": "text", "text": {"content": text}}],
            "checked": False,
        },
    }


def build_notion_children(source, region, start_dt, end_dt, summary_text, url):
    """공고 상세 페이지 내부를 4색 카드형 콜아웃과 체크리스트로 구성"""
    if start_dt and start_dt != "-" and end_dt:
        period_text = f"{start_dt} ~ {end_dt}"
    elif start_dt and start_dt != "-":
        period_text = f"공고일 {start_dt} (접수 일정은 아래 요약 참고)"
    else:
        period_text = end_dt or "공고문 확인"

    children = [
        {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": "📌"},
                "color": "gray_background",
                "rich_text": [
                    {"type": "text", "text": {"content": f"[{source} · {region}]  "}, "annotations": {"bold": True}},
                    {"type": "text", "text": {"content": f"일정: {period_text}   |   "}},
                    {
                        "type": "text",
                        "text": {"content": "👉 원문 공고 페이지 바로가기 ↗", "link": {"url": url}},
                        "annotations": {"bold": True},
                    },
                ],
            },
        }
    ]

    if not summary_text:
        children.append(
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "icon": {"type": "emoji", "emoji": "ℹ️"},
                    "color": "yellow_background",
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {
                                "content": "PDF 공고문이 첨부되지 않았거나 자동 추출 대상이 아닌 공고입니다. 위 링크에서 원문을 직접 확인하세요."
                            },
                        }
                    ],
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

    sections = {"1": [], "2": [], "3": [], "4": []}
    misc_lines = []
    current_sec = None

    for line in summary_text.splitlines():
        clean_line = line.strip()
        if not clean_line or clean_line in ("---", "***", "___"):
            continue

        sec_match = re.match(r"^(?:#{1,3}\s*|\*{0,2})([1-4])\.\s*(.+?)\*{0,2}$", clean_line)
        if sec_match:
            current_sec = sec_match.group(1)
            continue

        if current_sec in sections:
            sections[current_sec].append(clean_line)
        else:
            misc_lines.append(clean_line)

    for sec_num in ["1", "2", "3", "4"]:
        items = sections[sec_num]
        if not items:
            continue
        emoji, color, default_title = SECTION_STYLES[sec_num]
        nested_bullets = [make_bullet_block(item) for item in items][:80]

        card_block = {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": emoji},
                "color": color,
                "rich_text": [{"type": "text", "text": {"content": default_title}, "annotations": {"bold": True}}],
            },
        }
        if nested_bullets:
            card_block["callout"]["children"] = nested_bullets
        children.append(card_block)

    for line in misc_lines:
        children.append(make_bullet_block(line))

    children.append({"object": "block", "type": "divider", "divider": {}})
    children.append(
        {
            "object": "block",
            "type": "heading_3",
            "heading_3": {"rich_text": [{"type": "text", "text": {"content": "✅ 청약 준비 체크리스트"}}]},
        }
    )
    children.extend(
        [
            make_todo_block("공고문 원문 PDF에서 세부 자격요건 및 배점 기준 직접 확인"),
            make_todo_block("청약통장 납입횟수 및 1순위 해당 여부 확인"),
            make_todo_block("청약 접수 시작일·마감일 캘린더 알림 등록"),
        ]
    )

    return children[:100]


def resolve_deadline_iso(source, raw_end_date, summary_text):
    """캘린더 뷰용 접수마감일(YYYY-MM-DD) 추출: SH·iH 공고는 요약 본문의 청약접수 마감일 우선 사용"""
    if source in ("SH", "iH") and summary_text:
        for line in summary_text.splitlines():
            if "청약" in line or "접수" in line:
                dates = re.findall(r"(20\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})", line)
                if dates:
                    y, m, d = dates[-1]
                    return f"{y}-{int(m):02d}-{int(d):02d}"

    if raw_end_date:
        match = re.search(r"(20\d{2})[.\-/]?(\d{2})[.\-/]?(\d{2})", str(raw_end_date))
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def upload_to_notion(db_id, schema, source, title, region, start_dt, raw_end_date, url, summary_text):
    api_url = "https://api.notion.com/v1/pages"
    title_col = next((k for k, v in schema.items() if v.get("type") == "title"), "공고명")
    url_col = next((k for k, v in schema.items() if v.get("type") == "url"), "링크")
    date_col = next((k for k, v in schema.items() if v.get("type") == "date"), "접수마감일")

    properties = {
        title_col: {"title": [{"text": {"content": title}}]},
    }
    if "기관" in schema:
        properties["기관"] = {"select": {"name": source}}
    if "지역" in schema:
        properties["지역"] = {"select": {"name": region}}
    if url_col in schema:
        properties[url_col] = {"url": url}
    if "상태" in schema:
        st_type = schema["상태"].get("type")
        if st_type == "select":
            properties["상태"] = {"select": {"name": "검토전"}}
        elif st_type == "status":
            properties["상태"] = {"status": {"name": "검토전"}}

    iso_date = resolve_deadline_iso(source, raw_end_date, summary_text)
    if iso_date and date_col in schema:
        properties[date_col] = {"date": {"start": iso_date}}

    page_emoji = {"LH": "🏠", "SH": "🏙️", "iH": "🌊"}.get(source, "🏠")
    payload = {
        "parent": {"database_id": db_id},
        "icon": {"type": "emoji", "emoji": page_emoji},
        "properties": properties,
        "children": build_notion_children(source, region, start_dt, raw_end_date, summary_text, url),
    }

    res = requests.post(api_url, headers=NOTION_HEADERS, json=payload, timeout=20)
    if not res.ok:
        raise RuntimeError(f"Notion 업로드 오류 ({res.status_code}): {res.text}")


def notify_all(db_id, schema, source, title, region, start_dt, end_dt, url, pdf_bytes):
    summary_text = summarize_pdf(pdf_bytes)
    upload_to_notion(db_id, schema, source, title, region, start_dt, end_dt, url, summary_text)

    if DISCORD_WEBHOOK_URL:
        if start_dt != "-" and end_dt:
            period = f"{start_dt} ~ {end_dt}"
        elif start_dt != "-":
            period = f"공고일 {start_dt}"
        else:
            period = end_dt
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


def fetch_lh_notices(db_id, schema, history, existing_urls, existing_titles):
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

                    notify_all(db_id, schema, "LH", title, region, start_dt, end_dt, dtl_url, pdf_bytes)
                    history.add(notice_id)
                    existing_urls.add(dtl_url)
                    existing_titles.add(normalize_title(title))
                    new_count += 1
            except Exception as e:
                print(f"[LH 조회 오류] region={cnp_cd}, status={status}: {e}")

    return new_count


def fetch_sh_notices(db_id, schema, history, existing_urls, existing_titles):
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

            notify_all(db_id, schema, "SH", title, "서울특별시", "-", raw_date, full_url, pdf_bytes)
            history.add(notice_id)
            existing_urls.add(full_url)
            existing_titles.add(normalize_title(title))
            new_count += 1
    except Exception as e:
        print(f"[SH 크롤링 오류]: {e}")

    return new_count


IH_BASE = "https://www.ih.co.kr"
IH_LIST_URL = IH_BASE + "/main/bbs/bbsMsgList.do?cate1=general&bcd=notice&pgdiv=general&pgno={page}"
IH_MAX_PAGES = 2
# iH 게시판에는 모집 공고 외에 추첨결과·계약안내·상가 공고가 섞여 있어서 따로 걸러낸다
IH_EXCLUDE_WORDS = ["결과", "추첨", "지정", "계약체결", "입주안내", "일정 안내", "지연", "상가", "발표"]


def download_ih_pdf_bytes(detail_url, session):
    """iH 공고 상세 페이지의 첨부파일 중 '공고문' PDF를 우선 다운로드 (hwp만 있으면 None)"""
    try:
        res = session.get(detail_url, timeout=15)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        candidates = []
        for a in soup.select("a[href*='bbsMsgFileDown.do']"):
            href = a.get("href", "")
            name = a.get_text(" ", strip=True)
            if "bcd=notice" not in href or not name.lower().endswith(".pdf"):
                continue
            priority = 0 if "공고" in name else 1
            candidates.append((priority, name, urllib.parse.urljoin(IH_BASE, href)))

        for _, name, file_url in sorted(candidates):
            file_res = session.get(file_url, headers={"Referer": detail_url}, timeout=25)
            if file_res.ok and b"%PDF" in file_res.content[:1024]:
                print(f"[iH PDF 다운로드 성공] {name}")
                return file_res.content
        print(f"[iH PDF 없음] PDF 공고문 첨부가 없음(hwp 등): {detail_url}")
    except Exception as e:
        print(f"[iH PDF 다운로드 건너뜀] {detail_url}: {e}")
    return None


def fetch_ih_notices(db_id, schema, history, existing_urls, existing_titles):
    """인천도시공사(iH) 임대 입주자모집공고 게시판 크롤링"""
    new_count = 0
    session = requests.Session()
    session.headers.update(HTTP_HEADERS)

    for page in range(1, IH_MAX_PAGES + 1):
        try:
            res = session.get(IH_LIST_URL.format(page=page), timeout=15)
            res.raise_for_status()
            soup = BeautifulSoup(res.text, "html.parser")
        except Exception as e:
            print(f"[iH 목록 조회 오류] page={page}: {e}")
            continue

        for title_tag in soup.select("p.title a[href*='bbsMsgDetail.do']"):
            title = title_tag.get_text(strip=True)
            href = title_tag.get("href", "")

            if "모집" not in title or not any(kw in title for kw in KEYWORDS):
                continue
            if any(w in title for w in IH_EXCLUDE_WORDS):
                continue

            seq_match = re.search(r"msg_seq=(\d+)", href)
            if not seq_match:
                continue
            msg_seq = seq_match.group(1)
            notice_id = f"IH_{msg_seq}"
            # pgno 등 페이지 위치 파라미터를 빼고 고정 URL로 저장해야 중복 체크가 안정적이다
            detail_url = f"{IH_BASE}/main/bbs/bbsMsgDetail.do?msg_seq={msg_seq}&cate1=general&bcd=notice&pgdiv=general"

            if is_duplicate(notice_id, title, detail_url, history, existing_urls, existing_titles):
                continue

            item = title_tag.find_parent("li")
            date_tag = item.select_one("li[title='작성일']") if item else None
            posted_date = date_tag.get_text(strip=True) if date_tag else "-"

            pdf_bytes = download_ih_pdf_bytes(detail_url, session)
            # iH 목록에는 접수마감일이 없어서 end_dt는 비워두고, AI 요약의 청약접수 일정에서 마감일을 뽑는다
            notify_all(db_id, schema, "iH", title, "인천광역시", posted_date, "", detail_url, pdf_bytes)
            history.add(notice_id)
            existing_urls.add(detail_url)
            existing_titles.add(normalize_title(title))
            new_count += 1

    return new_count


if __name__ == "__main__":
    db_id = get_or_create_database()
    schema = inspect_database_schema(db_id)
    history = load_history()
    existing_urls, existing_titles = fetch_existing_notion_records(db_id, schema)

    lh_new = fetch_lh_notices(db_id, schema, history, existing_urls, existing_titles)
    sh_new = fetch_sh_notices(db_id, schema, history, existing_urls, existing_titles)
    ih_new = fetch_ih_notices(db_id, schema, history, existing_urls, existing_titles)
    save_history(history)
    print(f"완료 - LH 신규 {lh_new}건, SH 신규 {sh_new}건, iH 신규 {ih_new}건 노션 업로드 완료")

# END OF FILE
