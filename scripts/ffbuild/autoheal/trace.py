"""Operator-visible Pi trace. Only explicit public messages and tool activity."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

SHELL = {"powershell", "bash"}
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
SENSITIVE = re.compile(r"(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL|AUTHORIZATION)", re.I)
ASSIGNMENT = re.compile(
    r"""(?i)(\b(?:[\w.-]*[_-])?(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL|AUTHORIZATION)["']?[ \t]*[:=][ \t]*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s;,]+)""")
BEARER = re.compile(r"(?i)(\b(?:Bearer|Basic)[ \t]+)[A-Za-z0-9._~+/=-]+")
TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|sk-[A-Za-z0-9_-]{16,})\b")
URL_AUTH = re.compile(r"(https?://)[^\s/@]+:[^\s/@]+@")
PEM = re.compile(r"-----BEGIN [^\n]*PRIVATE KEY-----.*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)",re.S)


def redact(text: str) -> str:
    """Recognize credential syntax without accessing any environment or secret store."""
    text = ANSI.sub("", text).replace("\r\n","\n").replace("\r","\n")
    text = CONTROL.sub("", text)
    text = PEM.sub("[redacted private key]",text)
    text = BEARER.sub(r"\1[redacted]", text)
    text = ASSIGNMENT.sub(r"\1[redacted]", text)
    text = TOKEN.sub("[redacted]", text)
    return URL_AUTH.sub(r"\1[redacted]@", text)


def text_result(result: dict | None) -> str:
    return "\n".join(item["text"] for item in (result or {}).get("content", [])
                     if isinstance(item,dict) and item.get("type")=="text"
                     and isinstance(item.get("text"),str))


def public_summaries(message: dict) -> list[str]:
    """Pi's thinking field can contain private text. Only provider summary items qualify."""
    output = []
    for item in message.get("content", []):
        if not isinstance(item,dict) or item.get("type")!="thinking":
            continue
        signature = item.get("thinkingSignature")
        if not isinstance(signature,str):
            continue
        try:
            value = json.loads(signature)
        except (ValueError,TypeError):
            continue
        if not isinstance(value,dict) or value.get("type")!="reasoning":
            continue
        for part in value.get("summary") or []:
            if (isinstance(part,dict) and part.get("type")=="summary_text"
                    and isinstance(part.get("text"),str) and part["text"].strip()):
                output.append(part["text"])
    return output


class Trace:
    """Append one sanitized timeline across every resumed Pi turn.

    Record incremental shell output and the final structured result supplied
    by Pi, with explicit truncation flags. Never persist raw model events.
    """
    def __init__(self, directory: Path, *, resume: bool):
        self.directory=directory
        self.active: dict[str,dict] = {}
        self.turn=1
        self.path=directory/"agent-trace.jsonl"
        if resume and self.path.is_file():
            # No raw messages or model state are included in this file.
            with self.path.open(encoding="utf-8") as existing:
                for line in existing:
                    record=json.loads(line)
                    self.turn=max(self.turn,int(record["turn"])+1)
        mode="a" if resume else "w"
        self.trace=self.path.open(mode,encoding="utf-8")
        self.progress=(directory/"progress.log").open(mode,encoding="utf-8")

    def __enter__(self):
        self.record("turn_start", "Agent", "Starting repair turn "+str(self.turn))
        return self

    def __exit__(self,*args):
        self.trace.close()
        self.progress.close()

    def record(self, kind: str, label: str, text: str="", *, live: str | None=None, **fields):
        safe=redact(text)
        value={"time":datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
               "turn":self.turn,"event":kind,**{
                   k:redact(v) if isinstance(v,str) else v for k,v in fields.items()}}
        if safe:
            value["text"]=safe
        self.trace.write(json.dumps(value,ensure_ascii=False)+"\n")
        self.trace.flush()
        display=safe if live is None else redact(live)
        for line in display.splitlines():
            # Prefix every line, including untrusted stdout, and disable
            # GitHub Actions workflow-command interpretation.
            line=f"[{label}] "+line.replace("::",": :")
            print(line,flush=True)
            self.progress.write(line+"\n")
        self.progress.flush()

    def consume(self,event: dict):
        kind=event.get("type")
        if kind=="agent_start":
            self.record(kind,"Agent","Session started")
        elif kind=="agent_end":
            self.record(kind,"Agent","Turn completed")
        elif kind=="message_end":
            message=event.get("message") or {}
            if message.get("role")!="assistant":
                return
            for summary in public_summaries(message):
                self.record("reasoning_summary","Summary",summary)
            for part in message.get("content",[]):
                if isinstance(part,dict) and part.get("type")=="text" and isinstance(part.get("text"),str):
                    self.record("assistant_text","Agent",part["text"])
            reason=message.get("stopReason")
            if isinstance(reason,str):
                self.record("message_end","Agent","Response: "+reason,stop_reason=reason)
            error=message.get("errorMessage")
            if isinstance(error,str):
                self.record("model_error","Agent",error)
        elif kind=="tool_execution_start":
            call=event.get("toolCallId")
            tool=event.get("toolName")
            if not isinstance(call,str) or not isinstance(tool,str):
                return
            args=event.get("args") or {}
            command=args.get("command") if tool in SHELL else None
            path=args.get("path") if tool in {"read","write","edit"} else None
            self.active[call]={"tool":tool,"started":time.monotonic(),"output":""}
            detail=command if isinstance(command,str) else path if isinstance(path,str) else ""
            # Do not log arbitrary arguments, file write contents or complete
            # tool-call payloads; command and path are the actionable inputs.
            self.record("tool_start","Command" if tool in SHELL else "Tool",
                        tool+(": "+detail if detail else ""),
                        call_id=call,tool=tool,**({"command":command} if isinstance(command,str) else
                                                {"path":path} if isinstance(path,str) else {}),
                        **({"timeout_seconds":args["timeout"]} if type(args.get("timeout")) in (int,float) else {}))
        elif kind in {"tool_execution_update","tool_execution_end"}:
            call=event.get("toolCallId")
            if not isinstance(call,str) or call not in self.active:
                return
            state=self.active[call]
            tool=state["tool"]
            ended=kind=="tool_execution_end"
            result=event.get("result" if ended else "partialResult") or {}
            fields: dict = {}
            if tool in SHELL:
                raw=text_result(result)
                # Partial tool output can end in a fragment of a credential.
                # Stream completed lines only; the final event flushes the tail.
                if not ended:
                    raw=raw[:raw.rfind("\n")+1]
                text=redact(raw)
                previous=state["output"]
                if text!=previous:
                    if text.startswith(previous):
                        delta=text[len(previous):]
                        payload=delta
                        mode="append"
                    else:
                        old,new=previous.splitlines(),text.splitlines()
                        limit=min(len(old),len(new),256)
                        overlap=next((n for n in range(limit,0,-1) if old[-n:]==new[:n]),0)
                        delta="\n".join(new[overlap:])
                        payload=text
                        mode="snapshot"
                    state["output"]=text
                    self.record("tool_output","Output",payload,live=delta,
                                call_id=call,tool=tool,mode=mode)
                if ended:
                    structured=result.get("structuredContent") or {}
                    details=result.get("details") or {}
                    truncation=details.get("truncation") or {}
                    # The pinned shell tool returns a larger structured output
                    # than its streaming tail, without arbitrary file reads.
                    full=structured.get("output")
                    truncated=bool(structured.get("truncated",truncation.get("truncated",False)))
                    if isinstance(full,str):
                        full=redact(full)
                        if full!=text:
                            self.record("tool_result","Output",full,live="",call_id=call,
                                        tool=tool,truncated=truncated)
                    fields["truncated"]=truncated
                    if type(structured.get("exit_code")) is int:
                        fields["exit_code"]=structured["exit_code"]
            if ended:
                self.active.pop(call)
                failed=bool(event.get("isError") or result.get("isError"))
                elapsed=round(time.monotonic()-state["started"],3)
                # For non-shell tools, expose errors, not entire read contents.
                if failed and tool not in SHELL:
                    self.record("tool_error","Tool",text_result(result),call_id=call,tool=tool)
                status=f"{tool}: {'failed' if failed else 'completed'} ({elapsed:.3f}s)"
                if "exit_code" in fields:
                    status+=f"; exit {fields['exit_code']}"
                if fields.get("truncated"):
                    status+="; Pi output truncated (see native build logs for complete compiler evidence)"

                self.record("tool_end","Tool",status,call_id=call,tool=tool,
                            is_error=failed,elapsed_seconds=elapsed,**fields)
