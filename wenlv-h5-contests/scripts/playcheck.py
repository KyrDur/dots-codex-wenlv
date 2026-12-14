#!/usr/bin/env python3
"""Play a reviewed, self-contained H5 in an offline Chromium context. Never scores it."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone


def sha(data):
    return hashlib.sha256(data).hexdigest()


def require(ok, why):
    if not ok:
        raise ValueError(why)


def read_file(path, limit):
    require(not path.is_symlink() and path.is_file(), "输入须为已审阅的普通文件")
    with path.open("rb") as f:
        data = f.read(limit + 1)
    require(0 < len(data) <= limit, "文件为空或超出限制")
    return data


def no_duplicate_keys(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "计划含重复字段")
    return obj


def parse_plan(raw):
    p = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicate_keys)
    require(isinstance(p, dict) and set(p) == {"version", "viewports", "steps"}, "计划字段不符")
    require(isinstance(p["version"], str) and 0 < len(p["version"].strip()) <= 80, "缺作品版本")
    views, steps = p["viewports"], p["steps"]
    require(isinstance(views, list) and 1 <= len(views) <= 6, "需一至六个视口")
    for view in views:
        require(isinstance(view, dict) and set(view) == {"width", "height", "touch"}
                and type(view["touch"]) is bool and all(
                    type(view[k]) is int and 240 <= view[k] <= 2560 for k in ("width", "height")
                ), "视口参数无效")
    require(isinstance(steps, list) and 2 <= len(steps) <= 150, "计划需二至一百五十步")
    last_action = last_check = -1
    shots = set()
    for i, step in enumerate(steps):
        require(isinstance(step, dict) and len(step) == 1, "每步只能有一个动作")
        op, value = next(iter(step.items()))
        require(isinstance(value, str) and 0 < len(value.strip()) <= 240
                and all(c.isprintable() for c in value), "动作须为非空的简短文字")
        if op in ("button", "key"):
            if op == "key":
                require(value in ("Tab", "Shift+Tab", "Space", "Enter", "Escape",
                                  "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"), "按键不在允许范围")
            last_action = i
        elif op in ("expect", "expect_button"):
            last_check = i
        elif op == "shot":
            require(re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value)
                    and value.lower() not in shots | {"start", "end", "failure"}
                    and len(shots) < 16, "截图名重复、保留或无效")
            shots.add(value.lower())
        else:
            raise ValueError("不支持的动作")
    require(0 <= last_action < last_check, "至少一次交互，且末次交互后必须有可见结果断言")
    return p


# Only this static program is executed. The plan contains no JS, shell, URLs, or selectors.
RUNNER = r"""
'use strict';
const fs = require('node:fs');
const {createHash} = require('node:crypto');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {plan, html} = JSON.parse(fs.readFileSync(0, 'utf8'));
const stamp = () => new Date().toISOString();
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const origin = 'https://offline.invalid/index.html';
const policy = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; " +
  "img-src data: blob:; font-src data:; media-src data: blob:; base-uri 'none'; form-action 'none'";

async function play(browser, view, id) {
  const run = {view, started:stamp(), steps:[], screenshots:[], errors:[], passed:false};
  const ctx = await browser.newContext({
    viewport: {width:view.width, height:view.height}, isMobile:view.touch,
    hasTouch:view.touch, offline:true, serviceWorkers:'block', acceptDownloads:false, permissions:[]
  });
  const page = await ctx.newPage();
  page.setDefaultTimeout(4000);
  const fail = msg => { if (run.errors.length < 12) run.errors.push(String(msg).slice(0,350)); };
  const shot = async name => {
    const file = id + '-' + name + '.png';
    // Wait for short transitions, e.g. a revealed illustration. Never fast-forward the game.
    await page.waitForFunction(() => document.getAnimations().every(a =>
      a.playState!=='running' || !(a.effect?.getComputedTiming().endTime <= 1500)
    ), null, {timeout:2400});
    const size = await page.evaluate(() => [document.documentElement.scrollWidth,
                                            document.documentElement.scrollHeight]);
    const data = await page.screenshot({type:'png',fullPage:size[0]<=2560 && size[1]<=10000,timeout:5000});
    fs.writeFileSync(file,data,{flag:'wx', mode:0o600});
    run.screenshots.push({file, sha256:digest(data), bytes:data.length, at:stamp()});
  };
  try {
    let loaded = false;
    await ctx.route('**/*', async route => {
      const req = route.request();
      if (!loaded && req.url() === origin && req.isNavigationRequest() && req.method() === 'GET') {
        loaded = true;
        return route.fulfill({status:200, body:Buffer.from(html, 'utf8'),
          headers:{'content-type':'text/html; charset=utf-8','content-security-policy':policy}});
      }
      fail('Blocked outbound request');
      return route.abort();
    });
    page.on('pageerror', err => fail(err.message));
    page.on('console', msg => { if (msg.type()==='error') fail(msg.text()); });
    page.on('dialog', d => { fail('Unexpected dialog'); d.dismiss().catch(()=>{}); });
    page.on('download', d => { fail('Unexpected download'); d.cancel().catch(()=>{}); });
    ctx.on('page', tab => { fail('Unexpected popup'); tab.close().catch(()=>{}); });
    page.on('framenavigated', frame => {
      if (frame!==page.mainFrame() || frame.url()!==origin) fail('Unexpected navigation');
    });
    await page.goto(origin, {waitUntil:'load',timeout:10000});
    const check = async () => {
      if (!loaded || page.url()!==origin) throw Error('Page mismatch');
      const box = await page.evaluate(() => [document.documentElement.scrollWidth,innerWidth,
                                            document.documentElement.scrollHeight]);
      if (box[0] > box[1] + 1) throw Error('Horizontal overflow: ' + box[0] + ' > ' + box[1]);
      if (box[2] > 10000) throw Error('Full-page screenshot exceeds height limit');
      if (run.errors.length) throw Error('Browser error recorded');
    };
    await check();
    run.title = (await page.title()).slice(0,150);
    await shot('start');
    for (const [i, step] of plan.steps.entries()) {
      const [op,value] = Object.entries(step)[0];
      const row = {index:i+1,op,value,started:stamp(),passed:false};
      run.steps.push(row);
      const button = () => page.getByRole('button',{name:value,exact:true});
      if (op==='button') await (view.touch ? button().tap() : button().click());
      else if (op==='key') await page.keyboard.press(value);
      else if (op==='expect') await page.getByText(value,{exact:true}).waitFor({state:'visible'});
      else if (op==='expect_button') await button().waitFor({state:'visible'});
      else if (op==='shot') await shot(value);
      else throw Error('Unsupported step');
      await check();
      row.passed = true;
      row.finished = stamp();
    }
    await shot('end');
    await check();
    run.passed = true;
  } catch (e) {
    fail(e.message);
    try {
      await shot('failure');
    } catch (_) { fail('Failure screenshot unavailable'); }
  } finally {
    await ctx.close();
    run.finished = stamp();
  }
  run.passed = run.passed && !run.errors.length;
  return run;
}
(async () => {
  const browser = await chromium.launch({headless:true,chromiumSandbox:true,
    ...(process.env.CHROME_EXEC ? {executablePath:process.env.CHROME_EXEC} : {})});
  const runs = [];
  try {
    for (const [i,view] of plan.viewports.entries()) runs.push(await play(browser,view,i+1));
    process.stdout.write(JSON.stringify({chromium:browser.version(),node:process.version,runs}));
  } finally { await browser.close(); }
})().catch(e => {process.stderr.write(String(e.message).slice(0,350));process.exitCode=2;});
"""


def execute(payload, out):
    node = shutil.which("node")
    if not node:
        raise RuntimeError("未找到 Node.js，未执行实玩")
    # Resolve modules beside the reviewed tool, not from the HTML or output directory.
    env = {k: v for k, v in os.environ.items()
           if k in {"HOME", "USERPROFILE", "PATH", "SystemRoot", "SYSTEMROOT", "TMPDIR", "TMP",
                    "TEMP", "LANG", "LOCALAPPDATA", "XDG_CACHE_HOME", "PLAYWRIGHT_BROWSERS_PATH",
                    "PLAYWRIGHT_MODULE", "CHROME_EXEC"}}
    for key in ("PLAYWRIGHT_MODULE", "CHROME_EXEC"):
        if env.get(key):
            require(Path(env[key]).is_absolute(), "驱动路径须由本机环境指定为绝对路径")
    # The working directory is a clean new folder. Resolve the trusted dependency first.
    if not env.get("PLAYWRIGHT_MODULE"):
        found = subprocess.run([node, "-p", "require.resolve('playwright')"],
                               cwd=Path(__file__).resolve().parent, env=env, capture_output=True, timeout=10)
        require(found.returncode == 0, "未找到可信 Playwright 模块，请按 playcheck.md 配置")
        env["PLAYWRIGHT_MODULE"] = found.stdout.decode("utf-8").strip()
    proc = subprocess.run([node, "-e", RUNNER], input=json.dumps(payload, ensure_ascii=False).encode(),
                          cwd=out, env=env, capture_output=True, timeout=180)
    if proc.returncode:
        raise RuntimeError("浏览器不可用或执行中断 " + proc.stderr.decode("utf-8", "replace")[:350])
    result = json.loads(proc.stdout)
    require(len(result["runs"]) == len(payload["plan"]["viewports"]), "缺少视口记录")
    for run in result["runs"]:
        for item in run["screenshots"]:
            require(re.fullmatch(r"[0-9]+-[A-Za-z0-9_-]+\.png", item["file"]), "截图路径异常")
            raw = read_file(out / item["file"], 64 * 1024 * 1024)
            require(sha(raw) == item["sha256"] and len(raw) == item["bytes"], "截图校验失败")
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="在离线 Chromium 中执行已审阅的单文件 H5 交互计划")
    ap.add_argument("--html", type=Path, required=True)
    ap.add_argument("--sha256", required=True, help="独立审阅并固定的 HTML SHA-256")
    ap.add_argument("--plan", type=Path, required=True, help="UTF-8 JSON 交互计划")
    ap.add_argument("--out", type=Path, required=True, help="新建证据目录，禁止覆盖")
    args = ap.parse_args(argv)
    try:
        html = read_file(args.html, 16 * 1024 * 1024)
        require(sha(html) == args.sha256, "HTML 与预先核定的摘要不符")
        body = html.decode("utf-8")
        raw = read_file(args.plan, 64 * 1024)
        plan = parse_plan(raw)
        args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    report = dict(started=datetime.now(timezone.utc).isoformat(), html_sha256=sha(html),
                  plan_sha256=sha(raw), tool_sha256=sha(Path(__file__).read_bytes()),
                  version=plan["version"], passed=False, offline=True)
    code = 2
    try:
        report.update(execute({"plan": plan, "html": body}, args.out))
        report["passed"] = all(r["passed"] and len(r["steps"]) == len(plan["steps"])
                               and len(r["screenshots"]) >= 2 for r in report["runs"])
        code = 0 if report["passed"] else 1
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc).replace(str(Path.home()), "~")
    report["finished"] = datetime.now(timezone.utc).isoformat()
    data = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode()
    with (args.out / "report.json").open("xb") as f:
        f.write(data)
    with (args.out / "report.sha256").open("x", encoding="utf-8") as f:
        f.write(sha(data) + "  report.json\n")
    print(json.dumps({"passed": report["passed"], "report_sha256": sha(data),
                      "error": report.get("error")}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
