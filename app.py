import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import Flask, jsonify, render_template, request, send_file

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

DOWNLOAD_ROOT = Path("downloads").resolve()
DOWNLOAD_ROOT.mkdir(exist_ok=True)

TASK_TTL = 3600  # 任务完成后保留 1 小时
TASKS = {}
TASKS_LOCK = threading.Lock()

# B站 lan 代码 → MP4 字幕轨道 ISO 639-2 语言元数据
LAN_TO_ISO639 = {
    "zh-CN": "chi", "zh-Hans": "chi", "zh": "chi",
    "zh-Hant": "chi", "zh-TW": "chi", "zh-HK": "chi",
    "en-US": "eng", "en": "eng",
    "ja": "jpn", "ko": "kor",
    "yue": "chi", "fr": "fra", "de": "deu",
    "es": "spa", "ru": "rus",
}


# ============ 任务管理 ============

def new_task(bvid, total_pages):
    tid = uuid.uuid4().hex
    now = time.time()
    with TASKS_LOCK:
        TASKS[tid] = {
            "id": tid, "bvid": bvid, "status": "pending",
            "progress": 0.0, "total_pages": total_pages,
            "completed_pages": 0, "current_page": None,
            "current_title": None, "stage": None,
            "stage_progress": 0.0, "files": [], "error": None,
            "is_zip": False, "work_dir": None, "final_path": None,
            "created_at": now, "finished_at": None,
        }
    return tid


def update_task(tid, **kwargs):
    with TASKS_LOCK:
        t = TASKS.get(tid)
        if t is not None:
            t.update(kwargs)


def get_task(tid):
    with TASKS_LOCK:
        t = TASKS.get(tid)
        return dict(t) if t else None


def cleanup_tasks():
    now = time.time()
    removed = []
    with TASKS_LOCK:
        for tid, t in list(TASKS.items()):
            if t["finished_at"] and now - t["finished_at"] > TASK_TTL:
                removed.append(TASKS.pop(tid))
    for t in removed:
        wd = t.get("work_dir")
        if wd:
            shutil.rmtree(wd, ignore_errors=True)


def public_task_view(t):
    return {
        "id": t["id"], "bvid": t["bvid"], "status": t["status"],
        "progress": round(t["progress"], 2),
        "total_pages": t["total_pages"], "completed_pages": t["completed_pages"],
        "current_page": t["current_page"], "current_title": t["current_title"],
        "stage": t["stage"], "stage_progress": round(t["stage_progress"], 3),
        "files": t["files"], "error": t["error"], "is_zip": t["is_zip"],
        "download_url": f"/api/task/{t['id']}/download" if t["status"] == "done" else None,
    }


# ============ 通用工具 ============

def is_b23_short_link(text):
    """判断输入是否为 b23.tv 短链接"""
    try:
        hostname = (urlparse(text).hostname or "").lower()
        return hostname == "b23.tv"
    except Exception:
        return False


def expand_b23_url(short_url, cookies=None, timeout=10):
    """跟随 b23.tv 重定向，返回最终落地 URL；失败时返回 None"""
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    try:
        resp = requests.head(
            short_url, allow_redirects=True, timeout=timeout, headers=headers
        )
        # 某些短链服务对 HEAD 不友好，退回 GET（仅读 header，不下载 body）
        if resp.status_code >= 400:
            resp.close()
            resp = requests.get(
                short_url, allow_redirects=True, timeout=timeout,
                headers=headers, stream=True,
            )
        final_url = resp.url
        resp.close()
        return final_url
    except Exception:
        return None


def extract_bvid(text, cookies=None):
    """
    从用户输入中提取 BV 号。支持：
    - 直接 BV 号：BV1xx411c7mD
    - 完整链接：https://www.bilibili.com/video/BV1xx411c7mD/
    - 移动端链接：https://m.bilibili.com/video/BV1xx411c7mD.html
    - b23.tv 短链接：https://b23.tv/abc123（会先跟随重定向展开）
    """
    text = (text or "").strip()
    if not text:
        return None

    # 1. 直接是 BV 号
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", text):
        return text

    # 2. b23.tv 短链接：先展开重定向
    if is_b23_short_link(text):
        expanded = expand_b23_url(text, cookies=cookies)
        if not expanded:
            return None
        text = expanded

    # 3. 从（可能已展开的）URL 中提取 BV 号
    m = re.search(r"(BV[0-9A-Za-z]{10})", text)
    return m.group(1) if m else None


def sanitize_filename(name):
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    return name[:180] or "video"


def api_get(url, params, cookies=None):
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    resp = requests.get(url, params=params, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("message") or "B站接口返回错误")
    return data


def pick_best_stream(streams):
    return max(streams, key=lambda x: x["id"])


# ============ 字幕列表 ============

def _fetch_subtitle_list(bvid, cid, cookies):
    """查询单个分P的字幕轨道列表；失败时返回空列表，不阻塞解析。"""
    try:
        data = api_get(
            "https://api.bilibili.com/x/player/v2",
            {"bvid": bvid, "cid": cid},
            cookies=cookies,
        )
    except Exception:
        return []

    subtitle_info = data.get("data", {}).get("subtitle", {}) or {}
    subtitles = subtitle_info.get("subtitles") or []
    result = []
    for s in subtitles:
        url = s.get("subtitle_url", "")
        if url.startswith("//"):
            url = "https:" + url
        result.append({
            "lan": s.get("lan", ""),
            "lan_doc": s.get("lan_doc", ""),
            "subtitle_url": url,
            "ai_status": s.get("ai_status", 0),
        })
    return result


def get_pages(bvid, cookies=None, fetch_subtitles=True):
    data = api_get(
        "https://api.bilibili.com/x/web-interface/view",
        {"bvid": bvid},
        cookies=cookies,
    )
    raw_pages = data["data"]["pages"]
    pages = [
        {"cid": p["cid"], "page": p["page"], "title": p["part"] or f"P{p['page']}",
         "subtitles": []}
        for p in raw_pages
    ]

    if fetch_subtitles and cookies:
        with ThreadPoolExecutor(max_workers=5) as executor:
            future_map = {
                executor.submit(_fetch_subtitle_list, bvid, p["cid"], cookies): p
                for p in pages
            }
            for future in as_completed(future_map):
                p = future_map[future]
                try:
                    p["subtitles"] = future.result()
                except Exception:
                    p["subtitles"] = []

    return pages


# ============ 字幕下载与 SRT 转换 ============

def _format_srt_time(seconds):
    ms = int((seconds - int(seconds)) * 1000)
    s = int(seconds)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def download_subtitle_srt(subtitle_url, dest_path, cookies=None):
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    resp = requests.get(subtitle_url, headers=headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    body = data.get("body", [])
    lines = []
    for i, item in enumerate(body, 1):
        start = _format_srt_time(item["from"])
        end = _format_srt_time(item["to"])
        content = item["content"].replace("\n", " ").strip()
        lines.append(f"{i}\n{start} --> {end}\n{content}\n")
    dest_path.write_text("\n".join(lines), encoding="utf-8")


# ============ 视频下载 ============

def download_stream_with_progress(url, dest, cookies, progress_cb):
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    with requests.get(url, headers=headers, stream=True, timeout=(10, 60)) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        downloaded = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=256 * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        progress_cb(min(1.0, downloaded / total))


def _set_stage(tid, page_index, total_pages, stage, stage_progress, start_w, end_w):
    page_progress = start_w + (end_w - start_w) * stage_progress
    overall = (page_index + page_progress) / total_pages * 100.0
    update_task(tid, stage=stage, stage_progress=stage_progress, progress=overall)


def download_one_page(tid, bvid, page_info, out_dir, cookies, page_index,
                      total_pages, subtitle_lans=None):
    cid = page_info["cid"]
    page = page_info["page"]
    title = sanitize_filename(page_info["title"])
    safe_name = f"P{page}_{title}.mp4"
    output_path = out_dir / safe_name

    # 1. 取流
    stream_data = api_get(
        "https://api.bilibili.com/x/player/playurl",
        {"bvid": bvid, "cid": cid, "fnval": 16, "fourk": 1, "qn": 127},
        cookies=cookies,
    )
    dash = stream_data["data"].get("dash")
    if not dash:
        raise RuntimeError(f"P{page} 未返回 DASH 流，可能是旧格式或需要登录。")

    video_stream = pick_best_stream(dash["video"])
    audio_stream = max(dash["audio"], key=lambda x: x.get("bandwidth", 0))

    tmp_video = out_dir / f".{safe_name}.video.m4s"
    tmp_audio = out_dir / f".{safe_name}.audio.m4s"
    subtitle_srt_paths = []  # [(Path, lan_code)]

    try:
        # 2. 下载音视频轨
        _set_stage(tid, page_index, total_pages, "video", 0.0, 0.0, 0.45)
        download_stream_with_progress(
            video_stream["baseUrl"], tmp_video, cookies,
            lambda p: _set_stage(tid, page_index, total_pages, "video", p, 0.0, 0.45),
        )
        _set_stage(tid, page_index, total_pages, "audio", 0.0, 0.45, 0.90)
        download_stream_with_progress(
            audio_stream["baseUrl"], tmp_audio, cookies,
            lambda p: _set_stage(tid, page_index, total_pages, "audio", p, 0.45, 0.90),
        )

        # 3. 下载所有选中语言的字幕；当前分P没有该语言时静默跳过
        if subtitle_lans:
            subs = page_info.get("subtitles") or []
            for lan in subtitle_lans:
                target = next((s for s in subs if s["lan"] == lan), None)
                if not target:
                    continue
                srt_path = out_dir / f".{safe_name}.{lan}.srt"
                try:
                    download_subtitle_srt(target["subtitle_url"], srt_path, cookies)
                    subtitle_srt_paths.append((srt_path, lan))
                except Exception:
                    srt_path.unlink(missing_ok=True)

        # 4. 合并
        _set_stage(tid, page_index, total_pages, "merge", 0.0, 0.90, 1.0)
        cmd = ["ffmpeg", "-y", "-i", str(tmp_video), "-i", str(tmp_audio)]
        for srt_path, _ in subtitle_srt_paths:
            cmd.extend(["-i", str(srt_path)])

        cmd.extend(["-map", "0:v", "-map", "1:a"])
        for i in range(len(subtitle_srt_paths)):
            cmd.extend(["-map", f"{i + 2}:s"])

        cmd.extend(["-c:v", "copy", "-c:a", "copy"])
        if subtitle_srt_paths:
            cmd.extend(["-c:s", "mov_text"])
            for i, (_, lan) in enumerate(subtitle_srt_paths):
                iso = LAN_TO_ISO639.get(lan, "und")
                cmd.extend([f"-metadata:s:s:{i}", f"language={iso}"])

        cmd.extend(["-movflags", "+faststart", str(output_path)])

        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=1800)
        except FileNotFoundError:
            raise RuntimeError("未找到 ffmpeg，请先安装并加入 PATH。")
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"ffmpeg 合并失败：{e.stderr.decode(errors='ignore')[:500]}")
        _set_stage(tid, page_index, total_pages, "merge", 1.0, 0.90, 1.0)

    finally:
        tmp_video.unlink(missing_ok=True)
        tmp_audio.unlink(missing_ok=True)
        for srt_path, _ in subtitle_srt_paths:
            srt_path.unlink(missing_ok=True)

    return output_path


def run_download_task(tid, bvid, targets, cookies, subtitle_lans=None):
    work_dir = Path(tempfile.mkdtemp(dir=DOWNLOAD_ROOT))
    update_task(tid, status="running", work_dir=str(work_dir))
    completed = []

    try:
        total_pages = len(targets)
        for i, page_info in enumerate(targets):
            update_task(
                tid,
                current_page=page_info["page"],
                current_title=page_info["title"],
            )
            out = download_one_page(
                tid, bvid, page_info, work_dir, cookies,
                i, total_pages, subtitle_lans=subtitle_lans,
            )
            completed.append(out)
            update_task(tid, completed_pages=i + 1, files=[f.name for f in completed])

        if len(completed) == 1:
            final_path = completed[0]
            is_zip = False
        else:
            update_task(tid, stage="zip", stage_progress=0.0)
            zip_path = work_dir / f"{bvid}.zip"
            n = len(completed)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for idx, f in enumerate(completed):
                    zf.write(f, arcname=f.name)
                    sp = (idx + 1) / n
                    update_task(tid, stage="zip", stage_progress=sp,
                                progress=99.0 + sp)
            final_path = zip_path
            is_zip = True

        update_task(
            tid, status="done", progress=100.0, stage=None,
            stage_progress=1.0, final_path=str(final_path),
            is_zip=is_zip, finished_at=time.time(),
        )
    except Exception as e:
        update_task(tid, status="error", error=str(e), finished_at=time.time())


# ============ 收藏夹 ============

def parse_cookie_mid(cookies):
    if not cookies:
        return None
    for part in cookies.split(";"):
        part = part.strip()
        if part.startswith("DedeUserID="):
            val = part.split("=", 1)[1].strip()
            if val.isdigit():
                return int(val)
    return None


def get_fav_folders(mid, cookies):
    data = api_get(
        "https://api.bilibili.com/x/v3/fav/folder/created/list-all",
        {"up_mid": mid, "platform": "web"},
        cookies=cookies,
    )
    raw = data["data"]["list"] or []
    return [
        {"id": f["id"], "title": f["title"], "media_count": f["media_count"]}
        for f in raw
    ]


def get_fav_items(media_id, cookies, max_items=500):
    items = []
    pn = 1
    while len(items) < max_items:
        data = api_get(
            "https://api.bilibili.com/x/v3/fav/resource/list",
            {"media_id": media_id, "pn": pn, "ps": 20,
             "platform": "web", "order": "mtime"},
            cookies=cookies,
        )
        page_data = data["data"]
        medias = page_data.get("medias") or []
        for m in medias:
            if m.get("type") != 2 or m.get("attr") != 0:
                continue
            items.append({
                "bvid": m["bvid"], "title": m["title"],
                "page": m.get("page", 1),
            })
            if len(items) >= max_items:
                break
        if not page_data.get("has_more") or not medias:
            break
        pn += 1
    return items


# ============ 路由 ============

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/parse", methods=["POST"])
def api_parse():
    payload = request.get_json(silent=True) or {}
    raw_input = (payload.get("input") or "").strip()
    cookies = (payload.get("cookies") or "").strip() or None

    bvid = extract_bvid(raw_input, cookies=cookies)
    if not bvid:
        return jsonify({
            "error": "未识别到有效的 BV 号、视频链接或 b23 短链接。"
        }), 400

    try:
        pages = get_pages(bvid, cookies=cookies, fetch_subtitles=True)
    except Exception as e:
        return jsonify({"error": f"解析失败：{e}"}), 502

    return jsonify({"bvid": bvid, "pages": pages})


@app.route("/api/download", methods=["POST"])
def api_download_start():
    payload = request.get_json(silent=True) or {}
    bvid = (payload.get("bvid") or "").strip()
    selected_pages = payload.get("pages") or []
    all_pages = payload.get("all_pages") or []
    cookies = (payload.get("cookies") or "").strip() or None
    subtitle_lans = payload.get("subtitle_lans") or []

    if not bvid or not selected_pages or not all_pages:
        return jsonify({"error": "缺少参数。"}), 400

    if not isinstance(subtitle_lans, list):
        subtitle_lans = [subtitle_lans]

    page_map = {p["page"]: p for p in all_pages}
    targets = [page_map[n] for n in selected_pages if n in page_map]
    if not targets:
        return jsonify({"error": "所选分P不存在。"}), 400

    cleanup_tasks()

    tid = new_task(bvid, len(targets))
    threading.Thread(
        target=run_download_task,
        args=(tid, bvid, targets, cookies, subtitle_lans or None),
        daemon=True,
    ).start()

    return jsonify({"task_id": tid})


@app.route("/api/task/<tid>", methods=["GET"])
def api_task_status(tid):
    cleanup_tasks()
    t = get_task(tid)
    if not t:
        return jsonify({"error": "任务不存在或已过期"}), 404
    return jsonify(public_task_view(t))


@app.route("/api/task/<tid>/download", methods=["GET"])
def api_task_download(tid):
    t = get_task(tid)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    if t["status"] != "done":
        return jsonify({"error": "文件尚未就绪"}), 400
    path = Path(t["final_path"])
    if not path.exists():
        return jsonify({"error": "文件已过期"}), 410
    return send_file(
        path, as_attachment=True, download_name=path.name,
        mimetype="application/zip" if t["is_zip"] else "video/mp4",
    )


@app.route("/api/favorites", methods=["POST"])
def api_favorites():
    payload = request.get_json(silent=True) or {}
    cookies = (payload.get("cookies") or "").strip()
    if not cookies:
        return jsonify({"error": "读取收藏夹需要提供登录 Cookie。"}), 400
    mid = parse_cookie_mid(cookies)
    if not mid:
        return jsonify({
            "error": "Cookie 中未找到 DedeUserID，请确认粘贴的是完整登录 Cookie。"
        }), 400
    try:
        folders = get_fav_folders(mid, cookies)
    except Exception as e:
        return jsonify({"error": f"读取收藏夹失败：{e}"}), 502
    return jsonify({"mid": mid, "folders": folders})


@app.route("/api/favorites/items", methods=["POST"])
def api_favorites_items():
    payload = request.get_json(silent=True) or {}
    cookies = (payload.get("cookies") or "").strip()
    media_id = payload.get("media_id")
    if not cookies or not media_id:
        return jsonify({"error": "缺少 Cookie 或 media_id。"}), 400
    try:
        items = get_fav_items(int(media_id), cookies)
    except Exception as e:
        return jsonify({"error": f"读取收藏夹内容失败：{e}"}), 502
    return jsonify({"items": items})


if __name__ == "__main__":
    # use_reloader=False 避免热重载打断后台下载线程
    app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False)