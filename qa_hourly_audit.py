#!/usr/bin/env python3
"""
매시간 티스토리 AI 원고 자동 품질 점검 · 팩트체크 · PNG 카드 검증 러너
- 실시간 추천 키워드(/api/golden/realtime) 중 최근 미점검 키워드 1개를 자동 선정 (순환)
- /api/generate로 실제 원고 생성 + /api/seo/evaluate + /api/article/factcheck 실행
- 본문 결함(마크다운 ** 누출, 가명/플레이스홀더, 딱딱한 말투, 저품질 위험어, 억지 체크리스트 등) 정밀 탐지
- Headless Chrome에서 실제 #preview-body 및 3장 PNG 카드 렌더링 검증 + PNG 저장
- 테스트 원고는 DB에서 깔끔히 정리 (사용자 보관함 오염 방지)
"""
import os, re, sys, json, time, base64, subprocess, urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_PATH = os.path.join(BASE_DIR, "tistory_bot.py")
OUT_DIR = os.path.join(BASE_DIR, "qa_reports")
HISTORY_FILE = os.path.join(OUT_DIR, "tested_keywords.json")
LATEST_REPORT = os.path.join(OUT_DIR, "latest_audit.json")
PORT = int(os.getenv("QA_AUDIT_PORT", "8097"))

os.makedirs(OUT_DIR, exist_ok=True)


def strip_html(html: str) -> str:
    t = re.sub(r"<style[^>]*>.*?</style>", " ", html, flags=re.S | re.I)
    t = re.sub(r"<script[^>]*>.*?</script>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", "\n", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()


def post_json(url: str, data: dict, timeout: int = 75) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_json(url: str, timeout: int = 15) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_tested_keywords() -> list:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
    return []


def save_tested_keyword(kw: str):
    hist = load_tested_keywords()
    hist = [x for x in hist if x != kw]
    hist.append(kw)
    hist = hist[-60:]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=2)


def pick_recommended_keyword(base_url: str) -> tuple:
    tested = set(load_tested_keywords()[-20:])
    candidates = []
    try:
        res = get_json(f"{base_url}/api/golden/realtime?category=all", timeout=15)
        raw_data = res.get("data")
        if isinstance(raw_data, dict):
            items = raw_data.get("keywords") or raw_data.get("items") or []
        elif isinstance(raw_data, list):
            items = raw_data
        else:
            items = res.get("keywords") or []
        for it in items:
            if isinstance(it, dict):
                kw = (it.get("keyword") or it.get("title") or "").strip()
                cat = it.get("category") or "general"
                if kw and len(kw) >= 4 and re.search(r"[가-힣]", kw):
                    candidates.append((kw, cat))
            elif isinstance(it, str) and len(it.strip()) >= 4 and re.search(r"[가-힣]", it):
                candidates.append((it.strip(), "general"))
    except Exception as e:
        print(f"[QA] golden/realtime fetch warning: {e}")

    # 폴백 추천 키워드 풀
    fallback_pool = [
        ("금리 높은 파킹통장 추천 TOP 5, 2026 인기순위 총정리", "finance"),
        ("갤럭시 통화녹음 텍스트 변환 요약 설정 및 음질 개선법", "it"),
        ("2026 건강보험 피부양자 탈락 기준 및 지역가입자 전환 대처법", "finance"),
        ("역류성 식도염 수면 자세와 위산 역류 줄이는 생활 습관", "health"),
        ("아이폰 배터리 수명 오래 쓰는 충전 습관 및 최적화 설정", "it"),
        ("해외여행 기내 반입 금지 물품 및 보조배터리 규정 정리", "living"),
        ("연말정산 월세 세액공제 조건과 집주인 동의 없이 신청하는 법", "finance"),
        ("서울 근교 당일치기 힐링 드라이브 코스 추천 BEST 5", "living"),
    ]
    for kw, cat in fallback_pool:
        if not any(c[0] == kw for c in candidates):
            candidates.append((kw, cat))

    for kw, cat in candidates:
        if kw not in tested:
            return kw, cat
    return candidates[0]


def load_gemini_key() -> str:
    k = os.getenv("GEMINI_API_KEY", "").strip()
    if k:
        return k
    env_p = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_p):
        try:
            with open(env_p, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("GEMINI_API_KEY="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return ""


def audit_image_content_alignment(topic: str, title: str, h2s: list, plain_excerpt: str, card_paths: list) -> dict:
    """Gemini Vision 멀티모달로 3장 PNG 이미지가 실제 원고 내용·주제와 잘 맞는지 자동 정밀 검사"""
    api_key = load_gemini_key()
    if not api_key or not card_paths:
        return {"checked": False, "overall_score": None, "cards": []}

    card_desc = (
        "첨부된 2장의 블로그 인포그래픽 PNG 이미지(순서대로 카드 1: 16:9 대표 썸네일, 카드 2: 세로형 '한 장 요약' 6패널 포스터)"
        if len(card_paths) == 2
        else f"첨부된 {len(card_paths)}장의 블로그 인포그래픽 PNG 이미지(순서대로 카드 1: 대표 썸네일, 카드 2: 핵심/TOP 비교, 카드 3: 선택기준/요약/팁)"
    )
    parts = [
        {
            "text": (
                "당신은 한국 티스토리 블로그 편집장 겸 비주얼 QA 검수관입니다.\n"
                f"아래 원고 정보와 {card_desc}를 대조해서 **첨부된 모든 이미지가 원고 내용과 정확히 맞는지** 엄격하게 평가하세요. (첨부되지 않은 추가 카드 번호는 만들지 마세요.)\n\n"
                f"- 키워드: {topic}\n"
                f"- 원고 제목: {title}\n"
                f"- 소제목(H2): {', '.join(h2s)}\n"
                f"- 원고 본문 앞부분:\n{plain_excerpt[:900]}\n\n"
                "검사 기준:\n"
                "1. 그림/일러스트 아이콘과 상단 카테고리 배지가 원고 주제(금융/IT/건강/여행/생활 등)와 정확히 어울리는가?\n"
                "2. 이미지에 적힌 상품명·수치·핵심 포인트가 원고 내용과 일치하며, 엉뚱한 주제(예: 추천 글에 실천 가이드, IT 글에 금융/연금 문구)가 섞이지 않았는가?\n"
                "3. 마크다운 기호(**), 단어 붙음, 문장 중간 뚝 잘림, 텍스트 겹침, 어색한 해시태그가 없는가?\n\n"
                "반드시 아래 순수 JSON만 반환하세요:\n"
                "{\n"
                '  "overall_score": 0~100 정수,\n'
                '  "summary": "이미지-원고 일치도 한 줄 총평",\n'
                '  "cards": [\n'
                '    {"card_no": 1, "match_score": 0~100, "verdict": "pass 또는 fix_needed", "reason": "주제·내용 일치 여부 및 이상 여부 1문장", "fix_hint": "문제 있을 때만 수정 포인트(없으면 빈 문자열)"}\n'
                "  ]\n"
                "}"
            )
        }
    ]

    for p in card_paths[:3]:
        if os.path.exists(p):
            with open(p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            parts.append({"inline_data": {"mime_type": "image/png", "data": b64}})

    for model in ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.1-flash-lite"]:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            req = urllib.request.Request(
                url,
                data=json.dumps({
                    "contents": [{"parts": parts}],
                    "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1200, "responseMimeType": "application/json"},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            txt = data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
            txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.I)
            txt = re.sub(r"```\s*$", "", txt).strip()
            m = re.search(r"\{.*\}", txt, flags=re.S)
            if m:
                parsed = json.loads(m.group(0))
                parsed["checked"] = True
                parsed["model"] = model
                return parsed
        except Exception:
            continue
    return {"checked": False, "overall_score": None, "summary": "비전 일치도 검사 응답 지연", "cards": []}


def run_audit():
    env = os.environ.copy()
    env["PORT"] = str(PORT)
    env["NO_BROWSER"] = "1"
    env["DISABLE_HOURLY_RESEARCH_DAEMON"] = "1"
    base_url = f"http://127.0.0.1:{PORT}"
    srv = subprocess.Popen(
        [sys.executable, BOT_PATH, "--web"],
        cwd=BASE_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    created_article_id = None
    report = {
        "audited_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "keyword": "",
        "category": "",
        "title": "",
        "gen_seconds": 0.0,
        "plain_chars": 0,
        "h2_headings": [],
        "table_count": 0,
        "issues_found": [],
        "factcheck": {},
        "seo": {},
        "quality_bar": {},
        "png_cards": [],
        "chrome_severe_errors": [],
    }

    try:
        ready = False
        for _ in range(35):
            try:
                st = get_json(f"{base_url}/api/status", timeout=2)
                if st.get("status") == "online":
                    ready = True
                    break
            except Exception:
                time.sleep(0.4)
        if not ready:
            raise RuntimeError("Local test server failed to start on port " + str(PORT))

        topic, category = pick_recommended_keyword(base_url)
        report["keyword"] = topic
        report["category"] = category
        save_tested_keyword(topic)
        print(f"[QA] Selected recommended keyword: '{topic}' (category={category})")

        # 1. Generate article
        t0 = time.time()
        gen = post_json(f"{base_url}/api/generate", {"topic": topic}, timeout=80)
        report["gen_seconds"] = round(time.time() - t0, 1)
        if not gen.get("success") or not gen.get("html"):
            report["issues_found"].append(f"원고 생성 실패: {gen.get('error', 'empty html')}")
            raise RuntimeError("Article generation failed")

        created_article_id = gen.get("article_id")
        title = gen.get("title", topic)
        html = gen.get("html", "")
        plain = strip_html(html)

        report["title"] = title
        report["plain_chars"] = len(plain)
        h2s = [re.sub(r"<[^>]+>", "", m).strip() for m in re.findall(r"<h2[^>]*>(.*?)</h2>", html, flags=re.S | re.I)]
        report["h2_headings"] = h2s
        tables = re.findall(r"<table[^>]*>.*?</table>", html, flags=re.S | re.I)
        report["table_count"] = len(tables)

        # Save raw HTML for inspection if agent wants to read it
        with open(os.path.join(OUT_DIR, "latest_article.html"), "w", encoding="utf-8") as f:
            f.write(html)

        # 2. Automated static content checks
        if report["gen_seconds"] > 50:
            report["issues_found"].append(f"생성 속도 지연: {report['gen_seconds']}초 (목표 45초 이내)")
        if len(plain) < 1800:
            report["issues_found"].append(f"분량 부족: {len(plain)}자 (최소 1,800자 이상 권장)")
        if len(h2s) < 3:
            report["issues_found"].append(f"소제목(H2) 부족: {len(h2s)}개")

        md_leaks = re.findall(r"\*\*[^*\n]{1,50}\*\*|^#{2,4}\s|```", plain, flags=re.M)
        if md_leaks:
            report["issues_found"].append(f"마크다운 기호 노출 ({len(md_leaks)}건): {md_leaks[:4]}")

        placeholders = re.findall(r"A저축은행|B인터넷은행|C증권사|A은행|B은행|C은행|변동\(특판 확인\)|변동\(최신 확인\)|상품별 상이|OOO|XXX", plain)
        if placeholders:
            report["issues_found"].append(f"가명/빈칸 플레이스홀더 발견: {list(set(placeholders))}")

        if re.search(r"top\s*\d|best\s*\d|인기순위|추천", topic, flags=re.I) and "실천 가이드" in plain:
            report["issues_found"].append("추천/순위형 원고에 부적절한 '실천 가이드' 문구 혼입")

        robotic = re.findall(r"본 포스팅에서는|알아보겠습니다|살펴보겠습니다|결론적으로|이상으로 .* 마치겠습니다|주의하시기 바랍니다", plain)
        if robotic:
            report["issues_found"].append(f"딱딱한 AI 상투어 발견: {list(set(robotic))}")

        warm_cnt = len(re.findall(r"(?:해요|거든요|더라고요|네요|죠|이에요|예요|보세요|좋아요|추천해요)[.!?]?", plain))
        formal_cnt = len(re.findall(r"(?:습니다|입니다|됩니다|합니다)[.!?]", plain))
        if formal_cnt > warm_cnt and formal_cnt >= 8:
            report["issues_found"].append(f"말투가 다소 딱딱함 (친근어미 {warm_cnt} vs 딱딱한어미 {formal_cnt})")

        risk_words = [w for w in ["무조건", "100% 보장", "충격", "경악", "대박", "확정 수익", "원금 보장", "초특급"] if w in (title + " " + plain)]
        if risk_words:
            report["issues_found"].append(f"저품질 위험어 발견: {risk_words}")

        plain_lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
        if plain_lines:
            last_ln = plain_lines[-1]
            if not re.search(r'(?:[.!?…"”’\')~]|다|요|죠|까|네|군)\s*$', last_ln):
                report["issues_found"].append(f"원고 끝문장 미완결(중간 끊김 의심): '{last_ln[-25:]}'")

        # 3. SEO eval
        seo = post_json(f"{base_url}/api/seo/evaluate", {"html": html, "topic": topic, "title": title}, timeout=20)
        report["seo"] = seo.get("data") or {}
        if report["seo"].get("light") == "red":
            report["issues_found"].append(f"SEO 점수 미달(red): {report['seo'].get('total_score')}점 ({report['seo'].get('grade_desc', '')})")

        # 4. Fact-Check
        fc = post_json(f"{base_url}/api/article/factcheck", {"html": html, "topic": topic, "title": title}, timeout=55)
        report["factcheck"] = {
            "score": fc.get("overall_score"),
            "verdict": fc.get("overall_verdict"),
            "counts": fc.get("counts"),
            "summary": fc.get("summary"),
            "claims": fc.get("claims", [])[:6],
        }
        err_cnt = (fc.get("counts") or {}).get("error", 0)
        if err_cnt > 0:
            err_claims = [c.get("claim", "") for c in (fc.get("claims") or []) if c.get("status") == "error"]
            report["issues_found"].append(f"팩트체크 오류 {err_cnt}건: {err_claims}")

        # 5. Headless Chrome render + PNG cards export
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options

            opts = Options()
            opts.add_argument("--headless=new")
            opts.add_argument("--window-size=1440,1200")
            opts.set_capability("goog:loggingPrefs", {"browser": "ALL"})
            driver = webdriver.Chrome(options=opts)
            try:
                driver.get(f"{base_url}/")
                time.sleep(2.0)
                driver.execute_script(
                    """
                    const topic = arguments[0], title = arguments[1], html = arguments[2];
                    if (typeof switchTab === 'function') switchTab('report');
                    const rt = document.getElementById('report-title-heading');
                    if (rt) rt.textContent = title;
                    const pt = document.getElementById('preview-title');
                    if (pt) pt.textContent = title;
                    const pb = document.getElementById('preview-body');
                    if (pb) {
                        pb.innerHTML = html;
                        if (typeof window.ensureVisualMediaOnReport === 'function') {
                            window.ensureVisualMediaOnReport(topic);
                        }
                    }
                    """,
                    topic,
                    title,
                    html,
                )
                time.sleep(2.0)
                # Wait up to 22s for async AI 6-panel One-Page Poster upgrade to finish
                poster_upgraded = False
                for _ in range(44):
                    upgraded = driver.execute_script(
                        "return !!document.querySelector('[data-poster-upgraded=\"1\"]') || document.querySelectorAll('#preview-body [data-media-injected]').length >= 3;"
                    )
                    if upgraded:
                        poster_upgraded = bool(driver.execute_script("return !!document.querySelector('[data-poster-upgraded=\"1\"]');"))
                        break
                    time.sleep(0.5)
                report["poster_upgraded"] = poster_upgraded
                time.sleep(0.6)

                report["quality_bar"] = driver.execute_script(
                    """
                    return {
                        chars: document.getElementById('qb-chars')?.textContent || '',
                        read: document.getElementById('qb-readtime')?.textContent || '',
                        h2: document.getElementById('qb-h2')?.textContent || '',
                        safety: document.getElementById('qb-safety')?.textContent || ''
                    };
                    """
                )

                pngs = driver.execute_script(
                    """
                    const pb = document.getElementById('preview-body');
                    if (!pb) return [];
                    return Array.from(pb.querySelectorAll('img')).map(i => ({
                        alt: i.alt || '',
                        w: i.naturalWidth,
                        h: i.naturalHeight,
                        src: i.src.startsWith('data:image/png') ? i.src : ''
                    }));
                    """
                )
                saved_cards = []
                for stale_idx in range(1, 4):
                    stale_p = os.path.join(OUT_DIR, f"latest_card_{stale_idx}.png")
                    if stale_idx > len(pngs) and os.path.exists(stale_p):
                        try:
                            os.remove(stale_p)
                        except Exception:
                            pass
                for idx, item in enumerate(pngs[:3]):
                    if item.get("src"):
                        out_png = os.path.join(OUT_DIR, f"latest_card_{idx+1}.png")
                        with open(out_png, "wb") as f:
                            f.write(base64.b64decode(item["src"].split(",", 1)[1]))
                        saved_cards.append({"path": out_png, "w": item["w"], "h": item["h"], "alt": item["alt"][:60]})
                    if not item.get("w"):
                        report["issues_found"].append(f"이미지 #{idx+1} 렌더링 실패 (width=0)")
                report["png_cards"] = saved_cards
                if len(saved_cards) < 2:
                    report["issues_found"].append(f"인포그래픽 PNG 이미지 수 부족 ({len(saved_cards)}장)")

                # 6. Gemini Vision 멀티모달 이미지-본문 내용 일치도 자동 검사!
                if saved_cards:
                    vis = audit_image_content_alignment(
                        topic=topic,
                        title=title,
                        h2s=h2s,
                        plain_excerpt=plain[:1000],
                        card_paths=[c["path"] for c in saved_cards],
                    )
                    report["image_alignment"] = vis
                    for vc in (vis.get("cards") or []):
                        sc = vc.get("match_score")
                        vd = vc.get("verdict")
                        if (isinstance(sc, (int, float)) and sc < 85) or vd == "fix_needed":
                            cno = vc.get("card_no", "?")
                            reason = vc.get("reason", "내용 불일치")
                            hint = vc.get("fix_hint", "")
                            report["issues_found"].append(f"이미지 #{cno} 내용/시각 불일치 ({sc}점): {reason}" + (f" [수정힌트: {hint}]" if hint else ""))

                logs = driver.get_log("browser")
                severe = [
                    l.get("message", "")[:180]
                    for l in logs
                    if l.get("level") == "SEVERE"
                    and "favicon" not in l.get("message", "").lower()
                    and "getusermedia" not in l.get("message", "").lower()
                ]
                report["chrome_severe_errors"] = severe
                if severe:
                    report["issues_found"].append(f"브라우저 콘솔 SEVERE 오류 {len(severe)}건")
            finally:
                driver.quit()
        except Exception as ce:
            report["issues_found"].append(f"Chrome 렌더링 점검 예외: {ce}")

    finally:
        if created_article_id:
            try:
                post_json(f"{base_url}/api/articles/delete", {"id": created_article_id}, timeout=5)
            except Exception:
                pass
        srv.terminate()
        try:
            srv.wait(timeout=4)
        except Exception:
            srv.kill()

    with open(LATEST_REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n================ [HOURLY QA AUDIT SUMMARY] ================")
    print(f"Keyword   : {report['keyword']}")
    print(f"Title     : {report['title']}")
    print(f"Time/Size : {report['gen_seconds']}s | {report['plain_chars']} chars | H2={len(report['h2_headings'])} | Tables={report['table_count']}")
    print(f"FactCheck : score={report['factcheck'].get('score')} | {report['factcheck'].get('verdict')} | counts={report['factcheck'].get('counts')}")
    print(f"QualityBar: {report['quality_bar']}")
    print(f"PNG Cards : {len(report['png_cards'])} saved in {OUT_DIR}")
    ia = report.get("image_alignment") or {}
    if ia.get("checked"):
        print(f"Img Match : overall={ia.get('overall_score')}점 | {ia.get('summary', '')}")
        for vc in (ia.get("cards") or []):
            print(f"  - Card #{vc.get('card_no')}: {vc.get('match_score')}점 [{vc.get('verdict')}] {vc.get('reason','')}")
    print(f"Issues ({len(report['issues_found'])}):")
    for iss in report["issues_found"]:
        print(f"  - {iss}")
    print("===========================================================\n")


if __name__ == "__main__":
    run_audit()
