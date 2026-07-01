#!/usr/bin/env python3
"""一键AI短剧：一句话 → 生成 → 发抖音

用法:
  python one_shot.py "霸道总裁爱上保洁小妹"
  python one_shot.py "修仙三年归来发现公司被秘书夺走" --publish
  python one_shot.py "重生之我在古代当王妃" --publish --account acc_1
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

# ------ 路径配置 ------
PROJECT_ROOT = Path(__file__).resolve().parent
VENV_PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"
MPT_DIR = PROJECT_ROOT / "external" / "MoneyPrinterTurbo"
SAU_CLI = PROJECT_ROOT / "external" / "social-auto-upload" / "sau_cli.py"
OUTPUT_DIR = PROJECT_ROOT / "data" / "outputs"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

MPT_URL = "http://127.0.0.1:8080"
MPT_TASKS_DIR = MPT_DIR / "storage" / "tasks"


def generate_script(one_sentence: str) -> dict:
    """用 LLM 把一句话扩展成短剧文案"""
    system_prompt = """你是一个 AI 短剧编剧。根据用户提供的一句话创意，生成一个 30-60 秒的抖音竖屏短剧剧本。

输出格式（JSON）：
{
  "title": "短剧标题（不要超过15字）",
  "script": "完整的短剧旁白/对白，150-200字中文，适合语音合成，语气自然",
  "tags": ["标签1", "标签2", "标签3"]
}

要求：
- 剧情有冲突、有反转、有代入感
- 语言口语化，适合 TTS 朗读
- 适合 9:16 竖屏短视频
- 不要用特殊符号"""
    
    user_prompt = f"一句话创意：{one_sentence}"

    # 用项目的 LLM 配置（DeepSeek）
    # 直接读取 .env 文件
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
    
    from openai import OpenAI
    client = OpenAI(
        api_key=os.environ.get("OPENAI_API_KEY", ""),
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com/v1"),
    )
    resp = client.chat.completions.create(
        model="deepseek-chat",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.8,
        response_format={"type": "json_object"},
    )
    content = resp.choices[0].message.content or "{}"
    # 尝试解析 JSON
    result = json.loads(content)
    return {
        "title": result.get("title", one_sentence[:15]),
        "script": result.get("script", one_sentence),
        "tags": result.get("tags", ["AI短剧", "短剧"]),
    }


def create_mpt_task(script_info: dict) -> str:
    """创建 MPT 视频任务，返回 task_id"""
    payload = {
        "video_subject": script_info["title"],
        "video_script": script_info["script"],
        "video_aspect": "9:16",
        "voice_name": "zh-CN-XiaoxiaoNeural-Female",
        "bgm_type": "random",
        "subtitle_enabled": True,
        "video_terms": script_info["tags"],
        "video_source": "pexels",
    }
    # 如果有 pexels key 就尝试用 MPT 自动下载素材
    # 否则用纯色背景 + 字幕方案
    req = urllib.request.Request(
        f"{MPT_URL}/api/v1/videos",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        data = json.loads(resp.read())
        return data["data"]["task_id"]
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        raise RuntimeError(f"MPT 创建任务失败: {e.code} {body}")


def wait_for_mpt_task(task_id: str, timeout: int = 300) -> dict:
    """轮询等待 MPT 任务完成，返回产物路径"""
    start = time.time()
    while time.time() - start < timeout:
        req = urllib.request.Request(f"{MPT_URL}/api/v1/tasks/{task_id}")
        resp = urllib.request.urlopen(req, timeout=30)
        data = json.loads(resp.read())["data"]
        state = data.get("state")
        progress = data.get("progress", 0)
        
        # state: 1=pending, 2=running, 3=completed, 4=failed
        if state == 3:
            return data
        if state in (4, -1):
            # 下载素材失败（缺少 pexels key），回退本地合成
            print("  ⚠ MPT 素材下载失败，使用本地合成方案...")
            return {"state": "fallback", "task_id": task_id}
        if state == 2:
            # running - 继续等待
            pass
        
        elapsed = int(time.time() - start)
        print(f"  ⏳ 生成中... {progress}% ({elapsed}s)", end="\r")
        time.sleep(5)
    
    raise TimeoutError(f"MPT 任务超时 ({timeout}s)")


def compose_video_local(task_id: str, script_info: dict) -> str:
    """用本地 ffmpeg 合成视频（无需素材 key）"""
    task_dir = MPT_TASKS_DIR / task_id
    audio_file = task_dir / "audio.mp3"
    subtitle_file = task_dir / "subtitle.srt"
    
    # 等待 MPT 生成音频和字幕（最多等 180s）
    print("  ⏳ 等待 MPT 生成音频+字幕...", end="", flush=True)
    audio_ready = False
    srt_ready = False
    for i in range(90):
        if audio_file.exists() and audio_file.stat().st_size > 1024 and not audio_ready:
            audio_ready = True
            print(f" 音频就绪({audio_file.stat().st_size//1024}KB)", end="", flush=True)
        if subtitle_file.exists() and subtitle_file.stat().st_size > 50 and not srt_ready:
            srt_ready = True
            print(" 字幕就绪", end="", flush=True)
        if audio_ready and srt_ready:
            break
        time.sleep(2)
    print()
    
    if not audio_file.exists():
        raise RuntimeError("音频生成失败（超时 120s）")
    
    # 获取音频时长
    dur = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(audio_file)],
        capture_output=True, text=True, timeout=15
    ).stdout.strip()
    
    # 字幕文件不存在时跳过字幕
    has_subtitle = subtitle_file.exists()
    
    # 找中文字体
    font_candidates = [
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    font_path = ""
    for fp in font_candidates:
        if Path(fp).exists():
            font_path = fp
            break
    if not font_path:
        import glob
        chinese_fonts = glob.glob("/usr/share/fonts/**/*[Cc][Jj]*", recursive=True) \
                      + glob.glob("/usr/share/fonts/**/*wqy*", recursive=True) \
                      + glob.glob("/usr/share/fonts/**/*noto*", recursive=True) \
                      + glob.glob("/usr/share/fonts/**/*.ttc", recursive=True)
        if chinese_fonts:
            font_path = chinese_fonts[0]
    
    font_name = "WQY-MicroHei"
    if "DejaVu" in font_path:
        font_name = "DejaVu Sans"
    
    output = OUTPUT_DIR / f"ai_drama_{task_id[:8]}.mp4"
    
    # 用纯色背景 + 音频（有字幕则叠加字幕）
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"color=c=#1a1a2e:s=1080x1920:d={dur}:r=30",
        "-i", str(audio_file),
    ]
    if has_subtitle:
        cmd += ["-vf", f"subtitles={subtitle_file}:fontsdir='{Path(font_path).parent}':force_style='FontName={font_name},FontSize=26,PrimaryColour=&H00FFFFFF,Alignment=2,MarginV=100'"]
    cmd += [
        "-c:v", "libx264", "-preset", "fast",
        "-c:a", "aac", "-shortest", "-pix_fmt", "yuv420p",
        str(output),
    ]
    
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg 合成失败: {result.stderr[:500]}")
    
    return str(output)


def publish_to_douyin(video_path: str, title: str, tags: list[str], account: str = "acc_1"):
    """通过 social-auto-upload 发布到抖音"""
    sau_dir = PROJECT_ROOT / "external" / "social-auto-upload"
    
    # 检查登录状态
    check = subprocess.run(
        [str(VENV_PYTHON), "sau_cli.py", "douyin", "check", "--account", account],
        cwd=str(sau_dir), capture_output=True, text=True, timeout=60,
    )
    if check.returncode != 0:
        print(f"  ⚠ 抖音账号 {account} 未登录或 cookie 已过期")
        print(f"  → 请先执行: sau douyin login --account {account}")
        return False
    
    # 上传视频
    tag_str = ",".join(tags)
    cmd = [
        str(VENV_PYTHON), "sau_cli.py",
        "douyin", "upload",
        "--account", account,
        "--file", video_path,
        "--title", title,
        "--tags", tag_str,
    ]
    print(f"  🚀 发布中...")
    result = subprocess.run(cmd, cwd=str(sau_dir), capture_output=True, text=True, timeout=300)
    
    if result.returncode == 0:
        print(f"  ✅ 抖音发布成功！")
        print(f"  📺 视频: {video_path}")
        return True
    else:
        print(f"  ❌ 发布失败: {result.stderr[:500]}")
        return False


def main():
    parser = argparse.ArgumentParser(description="一句话AI短剧 → 生成 → 发抖音")
    parser.add_argument("prompt", help="一句话短剧创意，例如：'霸道总裁爱上保洁小妹'")
    parser.add_argument("--publish", action="store_true", help="生成后自动发布到抖音")
    parser.add_argument("--account", default="acc_1", help="抖音账号名（默认 acc_1）")
    parser.add_argument("--no-generate", action="store_true", help="跳过 LLM 剧本生成，直接用 prompt 作为文案")
    args = parser.parse_args()
    
    print(f"{'='*50}")
    print(f"🎬  AI 短剧生成器")
    print(f"{'='*50}")
    print(f"📝 创意: {args.prompt}")
    
    # Step 1: 生成剧本
    if args.no_generate:
        script_info = {
            "title": args.prompt[:15],
            "script": args.prompt,
            "tags": ["AI短剧"],
        }
    else:
        print(f"\n📖 Step 1/4: 生成短剧剧本...")
        script_info = generate_script(args.prompt)
        print(f"   标题: {script_info['title']}")
        print(f"   剧本: {script_info['script'][:80]}...")
        print(f"   标签: {', '.join(script_info['tags'])}")
    
    # Step 2: 创建 MPT 任务
    print(f"\n🔊 Step 2/4: 合成音频+字幕...")
    try:
        task_id = create_mpt_task(script_info)
        print(f"   任务ID: {task_id}")
    except Exception as e:
        print(f"   ❌ MPT 错误: {e}")
        print(f"   → 尝试直接合成...")
        task_id = "direct"
    
    # Step 3: 合成视频
    print(f"\n🎥 Step 3/4: 合成视频...")
    if task_id != "direct":
        task_result = wait_for_mpt_task(task_id, timeout=180)
        if task_result.get("state") == "fallback":
            video_path = compose_video_local(task_id, script_info)
        else:
            # MPT 完成，拿到视频路径
            videos = task_result.get("videos", [])
            if videos:
                video_path = videos[0]
                if video_path.startswith("/"):
                    video_path = str(MPT_DIR / "storage" / "tasks" / task_id / os.path.basename(video_path))
                else:
                    # URL 形式
                    video_path = f"{MPT_URL}{video_path}"
                print(f"   ✅ MPT 生成完成: {video_path}")
            else:
                video_path = compose_video_local(task_id, script_info)
    else:
        video_path = compose_video_local("direct", script_info)
    
    print(f"   ✅ 视频已生成: {video_path}")
    
    # Step 4: 发布到抖音
    if args.publish:
        print(f"\n📤 Step 4/4: 发布到抖音...")
        publish_to_douyin(video_path, script_info["title"], script_info["tags"], args.account)
    else:
        print(f"\n📤 Step 4/4: 跳过发布 (加 --publish 自动发抖音)")
        print(f"\n💡 手动发布命令:")
        print(f"  cd {PROJECT_ROOT}")
        print(f"  .venv/bin/sau douyin upload --account {args.account} \\")
        print(f"    --file '{video_path}' --title '{script_info['title']}' \\")
        print(f"    --tags {','.join(script_info['tags'])}")
    
    print(f"\n{'='*50}")
    print("✨ 完成！")
    print(f"{'='*50}")


if __name__ == "__main__":
    main()
