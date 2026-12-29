import base64
import hashlib
import io
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse, urlencode

import qrcode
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

# 可用环境变量 FFMPEG_BIN 指定 ffmpeg 可执行文件路径（例如 Termux 中指向其他构建）
FFMPEG_BIN = (os.environ.get("FFMPEG_BIN") or "ffmpeg").strip()

TASK_TTL = 3600
TASKS = {}
TASKS_LOCK = threading.Lock()

SHORT_LINK_HOSTS = {"b23.tv", "bili2233.cn"}

LAN_TO_ISO639 = {
    "zh-CN": "chi", "zh-Hans": "chi", "zh": "chi",
    "zh-Hant": "chi", "zh-TW": "chi", "zh-HK": "chi",
    "en-US": "eng", "en": "eng",
    "ja": "jpn", "ko": "kor",
    "yue": "chi", "fr": "fra", "de": "deu",
    "es": "spa", "ru": "rus",
}

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52
]
WBI_KEYS_CACHE = {"img_key": None, "sub_key": None, "expires_at": 0}
WBI_KEYS_LOCK = threading.Lock()

# ============ 服务端会话存储（Cookie）============
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
SESSION_META = {}
SESSION_TTL = 7 * 24 * 3600  # 7 天过期


# ============ WBI 签名 ============

def _get_mixin_key(orig):
    return "".join(orig[i] for i in MIXIN_KEY_ENC_TAB)[:32]


def _fetch_wbi_keys(cookies=None):
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    resp = requests.get(
        "https://api.bilibili.com/x/web-interface/nav",
        headers=headers, timeout=10,
    )
    data = (resp.json() or {}).get("data") or {}
    wbi_img = data.get("wbi_img") or {}
    img_url = wbi_img.get("img_url", "")
    sub_url = wbi_img.get("sub_url", "")
    if not img_url or not sub_url:
        raise RuntimeError("无法获取 WBI 密钥（nav 接口返回异常）")
    img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    return img_key, sub_key


def get_wbi_keys(cookies=None):
    with WBI_KEYS_LOCK:
        if WBI_KEYS_CACHE["expires_at"] > time.time() and WBI_KEYS_CACHE["img_key"]:
            return WBI_KEYS_CACHE["img_key"], WBI_KEYS_CACHE["sub_key"]
    img_key, sub_key = _fetch_wbi_keys(cookies)
    with WBI_KEYS_LOCK:
        WBI_KEYS_CACHE.update({
            "img_key": img_key, "sub_key": sub_key,
            "expires_at": time.time() + 3600,
        })
    return img_key, sub_key


def enc_wbi(params, cookies=None):
    img_key, sub_key = get_wbi_keys(cookies)
    mixin_key = _get_mixin_key(img_key + sub_key)
    params = dict(params)
    params["wts"] = int(time.time())
    params = dict(sorted(params.items()))
    filtered = {}
    for k, v in params.items():
        s = str(v)
        s = "".join(c for c in s if c not in "!'()*")
        filtered[k] = s
    query = urlencode(filtered)
    w_rid = hashlib.md5((query + mixin_key).encode()).hexdigest()
    filtered["w_rid"] = w_rid
    return filtered


def api_get_wbi(url, params, cookies=None):
    signed = enc_wbi(params, cookies=cookies)
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    resp = requests.get(url, params=signed, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("message") or "B站接口返回错误")
    return data


def get_playurl_data(bvid, cid, cookies, cur_language=None):
    params = {"bvid": bvid, "cid": cid, "fnval": 16, "fourk": 1, "qn": 127}
    if cur_language:
        params["cur_language"] = cur_language
    try:
        return api_get_wbi(
            "https://api.bilibili.com/x/player/wbi/playurl",
            params, cookies=cookies,
        )
    except Exception:
        return api_get(
            "https://api.bilibili.com/x/player/playurl",
            params, cookies=cookies,
        )


# ============ 服务端会话管理 ============

def get_session_cookie(request_obj):
    sid = request_obj.headers.get("X-Session-Id", "")
    if not sid:
        payload = request_obj.get_json(silent=True) or {}
        sid = payload.get("session_id", "")
    if not sid:
        return None, None
    with SESSIONS_LOCK:
        cookie = SESSIONS.get(sid)
        meta = SESSION_META.get(sid)
        if cookie and meta:
            if time.time() - meta["created_at"] > SESSION_TTL:
                SESSIONS.pop(sid, None)
                SESSION_META.pop(sid, None)
                return None, None
            meta["last_seen"] = time.time()
            return cookie, meta
    return None, None


def resolve_cookies(request_obj, payload):
    """优先服务端会话，其次请求体中的手动 Cookie"""
    cookie, _ = get_session_cookie(request_obj)
    if cookie:
        return cookie, "session"
    manual = (payload.get("cookies") or "").strip() or None
    return manual, "manual" if manual else "none"


def cleanup_sessions():
    now = time.time()
    with SESSIONS_LOCK:
        expired = [
            sid for sid, meta in SESSION_META.items()
            if now - meta["created_at"] > SESSION_TTL
        ]
        for sid in expired:
            SESSIONS.pop(sid, None)
            SESSION_META.pop(sid, None)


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
    cleanup_sessions()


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

def is_short_link(text):
    try:
        url = text if "://" in text else "https://" + text
        hostname = (urlparse(url).hostname or "").lower()
        return hostname in SHORT_LINK_HOSTS
    except Exception:
        return False


def expand_short_url(short_url, cookies=None, timeout=10):
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    try:
        url = short_url if "://" in short_url else "https://" + short_url
        resp = requests.head(
            url, allow_redirects=True, timeout=timeout, headers=headers
        )
        if resp.status_code >= 400:
            resp.close()
            resp = requests.get(
                url, allow_redirects=True, timeout=timeout,
                headers=headers, stream=True,
            )
        final_url = resp.url
        resp.close()
        return final_url
    except Exception:
        return None


def extract_bvid(text, cookies=None):
    text = (text or "").strip()
    if not text:
        return None

    if re.fullmatch(r"BV[0-9A-Za-z]{10}", text):
        return text

    if is_short_link(text):
        expanded = expand_short_url(text, cookies=cookies)
        if not expanded:
            return None
        text = expanded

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


# ============ 字幕 & AI 翻译探测 ============

def _fetch_subtitle_list_with_retry(bvid, cid, cookies, max_retries=3, delay=1.5):
    last_result = []
    for attempt in range(max_retries):
        try:
            data = api_get_wbi(
                "https://api.bilibili.com/x/player/wbi/v2",
                {"bvid": bvid, "cid": cid},
                cookies=cookies,
            )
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
            last_result = result

            if len(result) > 1 or attempt == max_retries - 1:
                return result
        except Exception:
            pass
        time.sleep(delay)
    return last_result


def _fetch_ai_trans_languages_with_retry(bvid, cid, cookies,
                                         max_retries=2, delay=1.0):
    """
    探测 AI 原声翻译语言列表。
    实际返回字段是 lang / title，而非 key / name。
    """
    if not cookies:
        return []
    for attempt in range(max_retries):
        try:
            data = get_playurl_data(bvid, cid, cookies, cur_language=None)
            language_info = data.get("data", {}).get("language") or {}
            if not language_info.get("support"):
                return []
            items = language_info.get("items") or []
            if items:
                result = []
                for it in items:
                    code = it.get("lang") or it.get("key") or it.get("lan") or ""
                    label = (
                        it.get("title") or it.get("name")
                        or it.get("lan_doc") or code
                    )
                    subtitle_lang = it.get("subtitle_lang") or ""
                    if code:
                        result.append({
                            "code": code,
                            "label": label,
                            "subtitle_lang": subtitle_lang,
                        })
                if result:
                    return result
        except Exception:
            pass
        time.sleep(delay)
    return []


def get_pages(bvid, cookies=None, fetch_subtitles=True, fetch_ai_trans=True):
    data = api_get(
        "https://api.bilibili.com/x/web-interface/view",
        {"bvid": bvid},
        cookies=cookies,
    )
    raw_pages = data["data"]["pages"]
    pages = [
        {"cid": p["cid"], "page": p["page"],
         "title": p["part"] or f"P{p['page']}",
         "subtitles": [], "ai_trans_languages": []}
        for p in raw_pages
    ]

    if cookies:
        if fetch_subtitles:
            with ThreadPoolExecutor(max_workers=5) as executor:
                future_map = {
                    executor.submit(
                        _fetch_subtitle_list_with_retry, bvid, p["cid"], cookies
                    ): p
                    for p in pages
                }
                for future in as_completed(future_map):
                    p = future_map[future]
                    try:
                        p["subtitles"] = future.result()
                    except Exception:
                        p["subtitles"] = []

        if fetch_ai_trans:
            with ThreadPoolExecutor(max_workers=5) as executor:
                future_map = {
                    executor.submit(
                        _fetch_ai_trans_languages_with_retry, bvid, p["cid"], cookies
                    ): p
                    for p in pages
                }
                for future in as_completed(future_map):
                    p = future_map[future]
                    try:
                        p["ai_trans_languages"] = future.result()
                    except Exception:
                        p["ai_trans_languages"] = []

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

STREAM_CHUNK_SIZE = 64 * 1024
STREAM_MAX_STALLED_ATTEMPTS = 6
STREAM_MAX_ATTEMPTS = 10000
STREAM_RETRY_BASE_DELAY = 1.0
STREAM_RETRY_MAX_DELAY = 8.0
CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)")


def download_stream_with_progress(url, dest, cookies, progress_cb,
                                  max_stalled_attempts=STREAM_MAX_STALLED_ATTEMPTS,
                                  max_attempts=STREAM_MAX_ATTEMPTS):
    """下载单个 DASH 流；连接中断时按已写入的字节数用 Range 续传。"""
    headers = dict(HEADERS)
    if cookies:
        headers["Cookie"] = cookies
    dest = Path(dest)
    total = 0
    last_error = None
    stalled_attempts = 0

    for attempt in range(max_attempts):
        downloaded = dest.stat().st_size if dest.exists() else 0
        if total and downloaded >= total:
            progress_cb(1.0)
            return

        attempt_start = downloaded
        req_headers = dict(headers)
        if downloaded > 0:
            req_headers["Range"] = f"bytes={downloaded}-"

        try:
            with requests.get(
                url, headers=req_headers, stream=True, timeout=(15, 60)
            ) as r:
                if r.status_code == 416 and downloaded > 0:
                    # Range 超出文件长度：要么已下完，要么续传位置不可用
                    m = re.match(r"bytes\s+\*/(\d+)",
                                 r.headers.get("Content-Range", ""))
                    if m and downloaded >= int(m.group(1)):
                        total = int(m.group(1))
                        progress_cb(1.0)
                        return
                    dest.unlink(missing_ok=True)
                    raise RuntimeError("服务器拒绝了续传请求")

                r.raise_for_status()

                if r.status_code == 206:
                    m = CONTENT_RANGE_RE.match(
                        r.headers.get("Content-Range", ""))
                    if not m or int(m.group(1)) != downloaded:
                        dest.unlink(missing_ok=True)
                        raise RuntimeError("续传区间不匹配，将从头重新下载")
                    if m.group(3) != "*":
                        total = int(m.group(3))
                else:
                    # 200：完整内容（首次下载，或服务器忽略了 Range）
                    if downloaded > 0:
                        downloaded = 0
                        dest.unlink(missing_ok=True)
                    length = r.headers.get("Content-Length", "")
                    if length.isdigit():
                        total = int(length)

                mode = "ab" if downloaded > 0 else "wb"
                with open(dest, mode) as f:
                    for chunk in r.iter_content(chunk_size=STREAM_CHUNK_SIZE):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                progress_cb(min(1.0, downloaded / total))

            if total > 0 and downloaded < total:
                raise RuntimeError(
                    f"连接提前中断：已下载 {downloaded}/{total} 字节"
                )
            if total == 0:
                progress_cb(1.0)
            return
        except Exception as e:
            last_error = e
            after = dest.stat().st_size if dest.exists() else 0
            if after > attempt_start:
                # 本次尝试有进展：短延迟后继续续传
                stalled_attempts = 0
                delay = 0.2
            else:
                stalled_attempts += 1
                if stalled_attempts >= max_stalled_attempts:
                    break
                delay = min(
                    STREAM_RETRY_MAX_DELAY,
                    STREAM_RETRY_BASE_DELAY * (2 ** (stalled_attempts - 1)),
                )
            time.sleep(delay)

    raise RuntimeError(
        f"下载失败（尝试 {attempt + 1} 次，连续 {stalled_attempts} 次无进展）：{last_error}"
    ) from last_error


def _set_stage(tid, page_index, total_pages, stage, stage_progress, start_w, end_w):
    page_progress = start_w + (end_w - start_w) * stage_progress
    overall = (page_index + page_progress) / total_pages * 100.0
    update_task(tid, stage=stage, stage_progress=stage_progress, progress=overall)


def download_one_page(tid, bvid, page_info, out_dir, cookies, page_index,
                      total_pages, subtitle_lans=None, ai_trans_langs=None):
    cid = page_info["cid"]
    page = page_info["page"]
    title = sanitize_filename(page_info["title"])
    safe_name = f"P{page}_{title}.mp4"
    output_path = out_dir / safe_name

    stream_data = get_playurl_data(bvid, cid, cookies)
    dash = stream_data["data"].get("dash")
    if not dash:
        raise RuntimeError(f"P{page} 未返回 DASH 流，可能是旧格式或需要登录。")
    video_stream = pick_best_stream(dash["video"])
    original_audio = max(dash["audio"], key=lambda x: x.get("bandwidth", 0))

    translated_audios = []
    if ai_trans_langs:
        for lang_code in ai_trans_langs:
            try:
                trans_data = get_playurl_data(bvid, cid, cookies,
                                              cur_language=lang_code)
                t_dash = trans_data["data"].get("dash")
                if not t_dash or not t_dash.get("audio"):
                    continue
                t_audio = max(t_dash["audio"],
                              key=lambda x: x.get("bandwidth", 0))
                if t_audio["baseUrl"] == original_audio["baseUrl"]:
                    continue
                translated_audios.append((t_audio, lang_code))
            except Exception:
                continue

    tmp_video = out_dir / f".{safe_name}.video.m4s"
    tmp_original_audio = out_dir / f".{safe_name}.audio.orig.m4s"
    translated_tmp = [
        (out_dir / f".{safe_name}.audio.{lang}.m4s", lang)
        for _, lang in translated_audios
    ]
    subtitle_srt_paths = []

    try:
        _set_stage(tid, page_index, total_pages, "video", 0.0, 0.0, 0.45)
        download_stream_with_progress(
            video_stream["baseUrl"], tmp_video, cookies,
            lambda p: _set_stage(tid, page_index, total_pages, "video", p, 0.0, 0.45),
        )

        _set_stage(tid, page_index, total_pages, "audio", 0.0, 0.45, 0.60)
        download_stream_with_progress(
            original_audio["baseUrl"], tmp_original_audio, cookies,
            lambda p: _set_stage(tid, page_index, total_pages, "audio", p, 0.45, 0.60),
        )

        n_trans = len(translated_audios)
        for i, ((t_audio, _), (tmp_path, _)) in enumerate(
            zip(translated_audios, translated_tmp)
        ):
            s_w = 0.60 + 0.30 * i / n_trans
            e_w = 0.60 + 0.30 * (i + 1) / n_trans
            _set_stage(tid, page_index, total_pages, "audio", 0.0, s_w, e_w)
            download_stream_with_progress(
                t_audio["baseUrl"], tmp_path, cookies,
                lambda p, s=s_w, e=e_w: _set_stage(
                    tid, page_index, total_pages, "audio", p, s, e
                ),
            )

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

        _set_stage(tid, page_index, total_pages, "merge", 0.0, 0.90, 1.0)
        cmd = [FFMPEG_BIN, "-y", "-i", str(tmp_video), "-i", str(tmp_original_audio)]
        for tmp_path, _ in translated_tmp:
            cmd.extend(["-i", str(tmp_path)])
        for srt_path, _ in subtitle_srt_paths:
            cmd.extend(["-i", str(srt_path)])

        cmd.extend(["-map", "0:v", "-map", "1:a"])
        for i in range(len(translated_tmp)):
            cmd.extend(["-map", f"{i + 2}:a"])
        sub_offset = 2 + len(translated_tmp)
        for i in range(len(subtitle_srt_paths)):
            cmd.extend(["-map", f"{sub_offset + i}:s"])

        cmd.extend(["-c:v", "copy", "-c:a", "copy"])
        if subtitle_srt_paths:
            cmd.extend(["-c:s", "mov_text"])

        cmd.extend(["-disposition:a:0", "default"])

        for i, (_, lang_code) in enumerate(translated_tmp):
            iso = LAN_TO_ISO639.get(lang_code, lang_code[:3].lower())
            cmd.extend([f"-metadata:s:a:{i + 1}", f"language={iso}"])

        for i, (_, lan) in enumerate(subtitle_srt_paths):
            iso = LAN_TO_ISO639.get(lan, "und")
            cmd.extend([f"-metadata:s:s:{i}", f"language={iso}"])

        cmd.extend(["-movflags", "+faststart", str(output_path)])

        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=1800)
        except FileNotFoundError:
            raise RuntimeError(
                f"未找到 ffmpeg（命令：{FFMPEG_BIN}），请先安装并加入 PATH，"
                "或用环境变量 FFMPEG_BIN 指定可执行文件路径。"
            )
        except subprocess.CalledProcessError as e:
            err_text = (e.stderr or b"").decode(errors="ignore")
            hint = ""
            if "CANNOT LINK EXECUTABLE" in err_text or (
                "library" in err_text and "not found" in err_text
            ):
                hint = (
                    "\n提示：Termux 中通常是 ffmpeg 与 libjxl 等依赖版本不一致，"
                    "请在 Termux 执行 pkg update && pkg upgrade -y；"
                    "如仍失败，再执行 pkg install -y --reinstall libjxl ffmpeg。"
                )
            raise RuntimeError(f"ffmpeg 合并失败：{err_text[:500]}{hint}")
        _set_stage(tid, page_index, total_pages, "merge", 1.0, 0.90, 1.0)

    finally:
        tmp_video.unlink(missing_ok=True)
        tmp_original_audio.unlink(missing_ok=True)
        for tmp_path, _ in translated_tmp:
            tmp_path.unlink(missing_ok=True)
        for srt_path, _ in subtitle_srt_paths:
            srt_path.unlink(missing_ok=True)

    return output_path


def run_download_task(tid, bvid, targets, cookies,
                      subtitle_lans=None, ai_trans_langs=None):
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
                tid, bvid, page_info, work_dir, cookies, i, total_pages,
                subtitle_lans=subtitle_lans,
                ai_trans_langs=ai_trans_langs,
            )
            completed.append(out)
            update_task(tid, completed_pages=i + 1,
                        files=[f.name for f in completed])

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


# ============ 路由：页面 ============

@app.route("/")
def index():
    return render_template("index.html")


# ============ 路由：二维码登录 ============

@app.route("/api/qr/generate", methods=["POST"])
def api_qr_generate():
    try:
        resp = requests.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
            headers=HEADERS, timeout=15,
        )
        data = resp.json()
        if data.get("code") != 0:
            return jsonify({"error": data.get("message", "生成二维码失败")}), 502
        qr_data = data["data"]
        url = qr_data["url"]
        qrcode_key = qr_data["qrcode_key"]

        qr = qrcode.QRCode(box_size=8, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        img_b64 = base64.b64encode(buf.getvalue()).decode()

        return jsonify({
            "qrcode_key": qrcode_key,
            "image_base64": f"data:image/png;base64,{img_b64}",
        })
    except Exception as e:
        return jsonify({"error": f"生成二维码失败：{e}"}), 502


@app.route("/api/qr/poll", methods=["POST"])
def api_qr_poll():
    payload = request.get_json(silent=True) or {}
    qrcode_key = (payload.get("qrcode_key") or "").strip()
    if not qrcode_key:
        return jsonify({"error": "缺少 qrcode_key"}), 400

    try:
        resp = requests.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
            params={"qrcode_key": qrcode_key},
            headers=HEADERS, timeout=15, allow_redirects=False,
        )
        data = resp.json()
        inner = data.get("data", {}) or {}
        status_code = inner.get("code", -1)

        if status_code != 0:
            status_map = {
                86101: "waiting",
                86090: "scanned",
                86038: "expired",
            }
            return jsonify({
                "status": status_map.get(status_code, "unknown"),
                "message": inner.get("message", ""),
            })

        # 登录成功：提取 Cookie
        cookie_dict = resp.cookies.get_dict()
        if not cookie_dict.get("SESSDATA"):
            raw_cookies = resp.headers.get("Set-Cookie", "")
            for part in raw_cookies.split(";"):
                part = part.strip()
                if "=" in part:
                    k, v = part.split("=", 1)
                    cookie_dict.setdefault(k.strip(), v.strip())

        sessdata = cookie_dict.get("SESSDATA", "")
        bili_jct = cookie_dict.get("bili_jct", "")
        dede_user_id = cookie_dict.get("DedeUserID", "")

        if not sessdata:
            return jsonify({"error": "登录成功但未提取到 SESSDATA，请重试。"}), 502

        cookie_str = (
            f"SESSDATA={sessdata}; bili_jct={bili_jct}; DedeUserID={dede_user_id}"
        )

        uname = ""
        try:
            nav_resp = requests.get(
                "https://api.bilibili.com/x/web-interface/nav",
                headers={**HEADERS, "Cookie": cookie_str}, timeout=10,
            )
            nav_data = nav_resp.json()
            if nav_data.get("data", {}).get("isLogin"):
                uname = nav_data["data"].get("uname", "")
        except Exception:
            pass

        sid = secrets.token_urlsafe(32)
        now = time.time()
        with SESSIONS_LOCK:
            SESSIONS[sid] = cookie_str
            SESSION_META[sid] = {
                "created_at": now,
                "last_seen": now,
                "uname": uname,
            }

        return jsonify({
            "status": "success",
            "session_id": sid,
            "uname": uname,
        })
    except Exception as e:
        return jsonify({"error": f"轮询失败：{e}"}), 502


@app.route("/api/session", methods=["GET"])
def api_session_info():
    cookie, meta = get_session_cookie(request)
    if not cookie:
        return jsonify({"logged_in": False})
    return jsonify({
        "logged_in": True,
        "uname": meta.get("uname", ""),
        "created_at": meta.get("created_at"),
    })


@app.route("/api/logout", methods=["POST"])
def api_logout():
    sid = request.headers.get("X-Session-Id", "")
    if not sid:
        payload = request.get_json(silent=True) or {}
        sid = payload.get("session_id", "")
    if sid:
        with SESSIONS_LOCK:
            SESSIONS.pop(sid, None)
            SESSION_META.pop(sid, None)
    return jsonify({"ok": True})


# ============ 路由：解析 / 下载 / 任务 ============

@app.route("/api/parse", methods=["POST"])
def api_parse():
    payload = request.get_json(silent=True) or {}
    raw_input = (payload.get("input") or "").strip()
    cookies, source = resolve_cookies(request, payload)

    bvid = extract_bvid(raw_input, cookies=cookies)
    if not bvid:
        return jsonify({
            "error": "未识别到有效的 BV 号、视频链接或 B站短链接（b23.tv / bili2233.cn）。"
        }), 400

    try:
        pages = get_pages(
            bvid, cookies=cookies,
            fetch_subtitles=True, fetch_ai_trans=True,
        )
    except Exception as e:
        return jsonify({"error": f"解析失败：{e}"}), 502

    return jsonify({"bvid": bvid, "pages": pages, "cookie_source": source})


@app.route("/api/download", methods=["POST"])
def api_download_start():
    payload = request.get_json(silent=True) or {}
    bvid = (payload.get("bvid") or "").strip()
    selected_pages = payload.get("pages") or []
    all_pages = payload.get("all_pages") or []
    cookies, _ = resolve_cookies(request, payload)
    subtitle_lans = payload.get("subtitle_lans") or []
    ai_trans_langs = payload.get("ai_trans_langs") or []

    if not bvid or not selected_pages or not all_pages:
        return jsonify({"error": "缺少参数。"}), 400

    if not isinstance(subtitle_lans, list):
        subtitle_lans = [subtitle_lans]
    if not isinstance(ai_trans_langs, list):
        ai_trans_langs = [ai_trans_langs]

    page_map = {p["page"]: p for p in all_pages}
    targets = [page_map[n] for n in selected_pages if n in page_map]
    if not targets:
        return jsonify({"error": "所选分P不存在。"}), 400

    cleanup_tasks()

    tid = new_task(bvid, len(targets))
    threading.Thread(
        target=run_download_task,
        args=(tid, bvid, targets, cookies,
              subtitle_lans or None, ai_trans_langs or None),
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


# ============ 路由：收藏夹 ============

@app.route("/api/favorites", methods=["POST"])
def api_favorites():
    payload = request.get_json(silent=True) or {}
    cookies, _ = resolve_cookies(request, payload)
    if not cookies:
        return jsonify({"error": "读取收藏夹需要登录，请扫码或粘贴 Cookie。"}), 400
    mid = parse_cookie_mid(cookies)
    if not mid:
        return jsonify({
            "error": "Cookie 中未找到 DedeUserID，请确认登录或粘贴完整 Cookie。"
        }), 400
    try:
        folders = get_fav_folders(mid, cookies)
    except Exception as e:
        return jsonify({"error": f"读取收藏夹失败：{e}"}), 502
    return jsonify({"mid": mid, "folders": folders})


@app.route("/api/favorites/items", methods=["POST"])
def api_favorites_items():
    payload = request.get_json(silent=True) or {}
    cookies, _ = resolve_cookies(request, payload)
    media_id = payload.get("media_id")
    if not cookies or not media_id:
        return jsonify({"error": "缺少登录状态或 media_id。"}), 400
    try:
        items = get_fav_items(int(media_id), cookies)
    except Exception as e:
        return jsonify({"error": f"读取收藏夹内容失败：{e}"}), 502
    return jsonify({"items": items})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False)
