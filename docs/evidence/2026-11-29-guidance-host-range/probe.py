#!/usr/bin/env python3
"""Functional probe: does the guidance plugin put its hint into a real host turn?

One real OpenClaw host of a given release, the real relaymind-guidance plugin, a real gateway
with word-match guidance, and a model double that records each request and answers by script.
No external model and no credential. Scenario "hint": the model double says "ok". Scenario
"strict": the model double first calls skills_read for a skill that was not selected, then says
"ok"; the plugin's limit must refuse that call.
"""

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HINT = "[RelayMind guidance, not from the user]"
SKILLS = {
    "pdf-merge": "Merge pdf documents into one file",
    "weather-report": "Read the weather forecast for a city",
    "git-history": "Explain the commit history of a repository",
}
PROMPT = "merge two pdf files"


def chunks(model, delta, finish):
    head = dict(id="double", object="chat.completion.chunk", created=0, model=model)
    parts = [
        dict(head, choices=[dict(index=0, delta=delta)]),
        dict(
            head,
            choices=[dict(index=0, delta={}, finish_reason=finish)],
            usage=dict(prompt_tokens=0, completion_tokens=0, total_tokens=0),
        ),
    ]
    return "".join(f"data: {json.dumps(p)}\n\n" for p in parts).encode() + b"data: [DONE]\n\n"


class Double:
    """An OpenAI-compatible model double on loopback."""

    def __init__(self, script):
        self.requests, self.script = [], list(script)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                step = outer.script.pop(0) if outer.script else "ok"
                model = body.get("model", "double")
                if step == "ok":
                    payload = chunks(model, dict(role="assistant", content="ok"), "stop")
                else:  # a tool call: (name, arguments)
                    call = dict(
                        index=0,
                        id="call_probe_1",
                        type="function",
                        function=dict(name=step[0], arguments=json.dumps(step[1])),
                    )
                    payload = chunks(
                        model, dict(role="assistant", content=None, tool_calls=[call]), "tool_calls"
                    )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def text_of(message):
    content = message.get("content")
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return str(content or "")


def start_gateway(repo, work, port):
    config = work / "relaymind.toml"
    config.write_text(
        f"""[server]
host = "127.0.0.1"
port = {port}
[store]
path = {json.dumps(str(work / "relaymind.sqlite3"))}
[skills]
roots = ["skills"]
[sandbox]
seed = "tests/fixtures/sandbox/baseline.json"
work_dir = {json.dumps(str(work / "sandbox"))}
[external_model]
base_url = "https://api.example.com/v1"
model = "your-model-id"
context_limit = 128000
[policy]
degraded_mode = false
enabled_workflows = []
[guidance]
enabled = true
keywords = "none"
picker = "none"
""",
        "utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "RELAYMIND_EXTERNAL_API_KEY"}
    process = subprocess.Popen(
        [str(repo / ".venv/bin/relaymind"), "serve", "--config", str(config)],
        cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    # Read the output on a thread, so the 60-second limit holds even if the gateway prints nothing.
    lines: queue.Queue = queue.Queue()

    def pump():
        for line in process.stdout:
            lines.put(line)
        lines.put(None)  # The gateway closed its output: it has stopped.

    threading.Thread(target=pump, daemon=True).start()
    token = None
    deadline = time.monotonic() + 60
    while token is None:
        try:
            line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if line is None:
            break
        if line.startswith("Application token:"):
            token = line.split(":", 1)[1].strip()
    if token is None:
        process.kill()
        raise SystemExit("the gateway did not start within 60 seconds")
    return process, token


def turn(openclaw, repo, work, name, double, gateway_port, token, limit):
    state = work / "state" / name
    shutil.rmtree(state, ignore_errors=True)
    state.mkdir(parents=True)
    workspace = work / "workspace"
    for skill, description in SKILLS.items():
        folder = workspace / "skills" / skill
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: {description}\n---\n\n# {skill}\n\n{description}.\n",
            "utf-8",
        )
    entry = dict(baseUrl=f"http://127.0.0.1:{gateway_port}/v1")
    if limit == "strict":
        entry["limit"] = "strict"
    config = dict(
        models=dict(providers=dict(double=dict(
            baseUrl=f"http://127.0.0.1:{double.port}/v1", api="openai-completions",
            apiKey="local-double",
            models=[dict(id="double-1", name="Model", reasoning=False, input=["text"],
                         contextWindow=128000, maxTokens=2048)],
        ))),
        tools=dict(toolSearch=False, allow=["read", "skills_read", "skills_search"]),
        skills=dict(limits=dict(maxSkillsInPrompt=0)),
        plugins=dict(
            load=dict(paths=[str(repo / "integrations/openclaw/guidance-plugin")]),
            entries={"relaymind-guidance": dict(
                enabled=True, hooks=dict(allowConversationAccess=True), config=entry)},
        ),
    )
    (state / "c.json").write_text(json.dumps(config), "utf-8")
    home = work / "home"
    home.mkdir(exist_ok=True)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
           "OPENCLAW_STATE_DIR": str(state), "RELAYMIND_APP_TOKEN": token}
    env.pop("RELAYMIND_EXTERNAL_API_KEY", None)
    done = subprocess.run(
        [str(openclaw), "agent", "exec", "--config", str(state / "c.json"), "--state-dir",
         str(state), "--cwd", str(workspace), "--model", "double/double-1", "--json",
         "--timeout", "150", PROMPT],
        env=env, capture_output=True, text=True, timeout=240,
    )
    return done


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--openclaw", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--gateway-port", type=int, default=18190)
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    version = subprocess.run([str(args.openclaw), "--version"], capture_output=True, text=True)
    release = (re.search(r"\d{4}\.\d+\.\d+(?:-[\w.]+)?", version.stdout) or [None])[0]
    gateway, token = start_gateway(args.repo, args.work, args.gateway_port)
    result = dict(host_release=release, prompt=PROMPT, offered=sorted(SKILLS), scenarios={})
    try:
        # Scenario "hint".
        double = Double(["ok"])
        done = turn(args.openclaw, args.repo, args.work, "hint", double, args.gateway_port, token, "hint")
        first = double.requests[0] if double.requests else {}
        prompt_text = "\n".join(text_of(m) for m in first.get("messages", []))
        at = prompt_text.find(HINT)
        line = prompt_text[at:].split("\n\n")[0][:400] if at >= 0 else None
        result["scenarios"]["hint"] = dict(
            host_exit=done.returncode,
            model_requests=len(double.requests),
            hint_seen=at >= 0,
            hint_names_pdf_merge=bool(line and "pdf-merge" in line),
            hint_names_other_skills=bool(line and any(s in line for s in SKILLS if s != "pdf-merge")),
            hint_text=line,
            host_listed_skills_in_prompt="<available_skills>" in prompt_text,
            tools_offered=sorted(t.get("function", {}).get("name", "") for t in first.get("tools", [])),
        )
        # Scenario "strict": the model double asks for a skill that was not selected.
        double = Double([("skills_read", {"name": "weather-report"}), "ok"])
        done = turn(args.openclaw, args.repo, args.work, "strict", double, args.gateway_port, token, "strict")
        second = double.requests[1] if len(double.requests) > 1 else {}
        tool_results = [text_of(m) for m in second.get("messages", []) if m.get("role") == "tool"]
        result["scenarios"]["strict"] = dict(
            host_exit=done.returncode,
            model_requests=len(double.requests),
            tool_result=(tool_results[-1][:400] if tool_results else None),
            # The plugin's own refusal line, naming the refused skill and the selected one.
            refused=any(
                t.startswith("RelayMind limit:")
                and "skill weather-report is not selected" in t
                and "pdf-merge" in t
                for t in tool_results
            ),
        )
    finally:
        gateway.terminate()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
