"""One turn of an idea's conversation: take in the engineer's new messages, run the agent (its progress published
live), and post the reply, and any plan version it proposes, back to the idea."""

import time
import uuid
from datetime import date, datetime

from .. import runs as run_log
from ..config import STATE_DIR, log
from . import memory as agent_memory
from . import plan as plans
from . import policy, screens, state
from .context import fresh_context
from .images import Images

FIX_PLAN = ("The nestor-plan block in your last reply could not be used: {error}. Reply with only the corrected "
            "nestor-plan block (your answer and screens were kept).")
FIX_MEMORY = ("The agent-memory block in your last reply could not be used: {error}. Reply with only the corrected "
              "agent-memory block.")
DENIED_RESUMES = 2           # times a turn the CLI ended on a refused tool is resumed (Engine.denied_retry)
FLUSH_SECONDS = 0.3          # text is published in small batches, not per token


class Conversation:
    def __init__(self, agent, client, progress, launcher, kb, project_codes, map_path, milestones=None,
                 renderer=None, project_ids=None, images=None, memory=None, consolidator=None):
        self.agent, self.client, self.progress, self.launcher, self.kb = agent, client, progress, launcher, kb
        self.project_codes, self.map_path = project_codes, map_path
        self.milestones = milestones          # project name -> its milestone names (None: not checked)
        self.project_ids = project_ids        # () -> project name -> id (None: home project not named)
        self.memory = memory                  # memory.MemoryStore, or None: memory writes off (replays, the sim)
        self.consolidator = consolidator      # consolidation.Consolidator: run after a memory write, when due
        self.renderer = renderer              # render.Renderer: screens -> PNG
        self.images = images or Images(client, STATE_DIR / "ideas", agent.name)   # image references -> files

    def home_line(self, idea):
        """Which project the idea belongs to, or "" when unknown (an idea without a project, e.g. in the sim)."""
        pid = (idea or {}).get("projectId")
        if not pid or not self.project_ids:
            return ""
        codes = self.project_codes()
        name = next((n for n, i in self.project_ids().items() if str(i) == str(pid)), None)
        return f"- This idea belongs to {name} (short code {codes[name]}).\n" if name in codes else ""

    def system_prompt(self, idea=None, fresh=True):
        projects = "\n".join(f"- {name} (short code {code})" for name, code in self.project_codes().items())
        lessons = self.memory.lessons() if self.memory and fresh else ""   # a fresh session's input only (contract §4)
        lessons = f"## Lessons you have learned (follow them)\n{lessons}\n\n" if lessons else ""
        return (f"{self.agent.role_prompt}\n\n{lessons}## This session\n- Today is {date.today().isoformat()}. You work for "
                f"{self.agent.reviewer_name}; they approve your plans, and the issues are created assigned to them.\n"
                f"{self.home_line(idea)}- Projects you can plan issues in:\n{projects}\n"
                f"- Your knowledge map: {self.map_path.as_posix()}")

    def has_unanswered(self, idea_id):
        data = self.client.idea(idea_id)
        return bool(policy.unanswered(data["messages"], state.get(self.agent.name, idea_id).get("answered_upto")))

    def turn(self, idea_id, on_run):
        """Answer what the engineer wrote since the last turn. `on_run(run)` hands out the running process so Stop
        can reach it. The messages count as answered only once a reply or an error is posted, so a turn cut off
        (Talos stopped, Gaia unreachable) is taken up again by the next reconcile. False: nothing to answer."""
        data = self.client.idea(idea_id)
        idea, messages = data["idea"], data["messages"]
        st = state.get(self.agent.name, idea_id)
        new = policy.unanswered(messages, st.get("answered_upto"))
        if not new:
            return False
        resume = self._resumable(idea, st)
        prompt = self._prompt(idea, messages, new, st, data.get("plans") or [], resume)
        self.kb.ensure_fresh(lambda text: self.progress.publish(idea, {"phase": "step", "text": text}))
        answered = self._converse(idea, prompt, resume, (st.get("session_cost_usd") or 0) if resume else 0, on_run)
        state.update(self.agent.name, idea_id, answered_upto=new[-1]["id"],
                     **({"note": ""} if answered and st.get("note") else {}))
        return True

    def close_session(self, idea_id):
        """End the idea's Claude session, e.g. once a plan is created: the next turn starts fresh from the created
        plans instead of replaying an ever-growing session."""
        if self.agent.session["resetOnCreatedPlan"]:
            state.close_session(self.agent.name, idea_id)

    def _resumable(self, idea, st, now=None):
        """The Claude session to resume, or None to start fresh (contract section 6): not one idle longer than
        idleMinutes, nor one whose last run peaked above maxContextTokens. An unknown end time or peak doesn't
        block the resume (the first turns of a session have no history to judge by)."""
        session_id = st.get("session_id")
        if not session_id:
            return None
        limits = self.agent.session
        ended = st.get("last_ended_at")
        idle = None
        try:
            idle = ((now or datetime.now().astimezone()) - datetime.fromisoformat(ended)).total_seconds() / 60 if ended else None
        except (ValueError, TypeError):
            pass   # a malformed or naive time counts as unknown
        if idle is not None:
            if idle > limits["idleMinutes"]:
                log(f"idea #{idea['id']}: session idle {idle:.0f} min (> {limits['idleMinutes']}), starting fresh",
                    self.agent.name)
                return None
        peak = run_log.peak_context(session_id)
        if peak and peak > limits["maxContextTokens"]:
            log(f"idea #{idea['id']}: session peaked at {peak} tokens (> {limits['maxContextTokens']}), starting "
                "fresh", self.agent.name)
            return None
        return session_id

    def _prompt(self, idea, messages, new, st, plans, resume=None):
        said = "\n\n".join(self.images.resolve(idea["id"], m["body"]) for m in new)
        note = f"[Note from Talos] {st['note']}\n\n" if st.get("note") else ""
        if resume:
            return f"{note}{said}"
        before = messages[:next(i for i, m in enumerate(messages) if m["id"] == new[0]["id"])]
        working = self.memory.state(idea["id"]) if self.memory else None
        context = fresh_context(before, plans, lambda body: self.images.resolve(idea["id"], body), working)
        return f"{note}Idea #{idea['id']}: {idea['title']}\n\n{context}The engineer says:\n\n{said}"

    # -- one run --------------------------------------------------------------------------------------------------

    def _converse(self, idea, prompt, session_id, session_cost, on_run):
        """Run the agent, render the screens it designed, store the plan it proposed, post the reply. An invalid
        plan gets one correction round (asking only for the plan block). True if it answered; either way a reply or
        an error has been posted."""
        result, steps, session, cost = self._run(idea, prompt, session_id, session_cost, on_run)
        result, steps, session, cost = self._resume_denied(idea, result, steps, session, session_cost, cost, on_run)
        cut = None if result["is_error"] else self.launcher.engine.refused(result)
        if cut and not (result.get("text") or "").strip():
            self.client.post(idea["id"], "error", f"The agent's turn ended without a reply: {cut}", steps=steps,
                             cost=cost)
            log(f"idea #{idea['id']}: ended on a refused tool", self.agent.name)
            return False
        if result["is_error"]:
            self.client.post(idea["id"], "error", self._error_text(result), steps=steps, cost=cost)
            log(f"idea #{idea['id']}: {result.get('subtype')}", self.agent.name)
            return False
        text, raw = plans.extract(reply_text(result))
        text, designed, problems = screens.extract(text)
        text, memory_raw = agent_memory.extract(text)
        if cut:
            problems.append(f"This reply may be unfinished: {cut}")
        screen_refs, rendered, failed = self._render(idea, designed, problems)
        plan_id = None
        if raw is not None:
            plan_id, error = self._add_plan(idea, raw, failed, problems, rendered)
            if error:
                self.progress.publish(idea, {"phase": "step", "text": "The plan block had problems; correcting it"})
                fix, fix_steps, session, fix_cost = self._run(idea, FIX_PLAN.format(error=error), session,
                                                              result.get("cost") or session_cost, on_run)
                steps, cost = steps + fix_steps, cost + fix_cost
                fixed = None if fix["is_error"] else plans.extract(reply_text(fix))[1]
                if fixed is not None:
                    plan_id, error = self._add_plan(idea, fixed, failed, problems, rendered)
                if error:
                    problems.append(f"The plan in this reply could not be used: {error}")
        block, session, steps, cost = self._memory_block(idea, memory_raw, result, session, steps, cost, on_run)
        body = (text or "(no reply)") + "".join(f"\n\n> {p}" for p in problems)
        self.client.post(idea["id"], "agent", body, steps=steps, plan_id=plan_id, cost=cost, screens=screen_refs)
        if block:
            self.memory.write(idea["id"], block, session)
            if block["lessons"] and self.consolidator:   # only new candidates can make it due
                self.consolidator.after_write(on_run)
        log(f"idea #{idea['id']}: replied (${cost:.2f})" + (" with a plan" if plan_id else "")
            + (f", {len(screen_refs)} screen(s)" if screen_refs else ""), self.agent.name)
        return True

    def _run(self, idea, prompt, session_id, session_cost, on_run):
        """One `claude -p` run, streamed and recorded in talos.db's runs (what `talos status` and `talos runs`
        show). Returns (result, steps, session, this run's cost)."""
        model, live_id = self.agent.model_default, session_id or str(uuid.uuid4())
        started = datetime.now().astimezone()
        run_id = run_log.start(self.agent.name, str(idea["id"]), None, model, live_id, bool(session_id),
                               run_log.IDEA, started.isoformat(timespec="seconds"), summary=idea.get("title"))
        result, session, cost, run = None, session_id, None, None
        try:
            run = self.launcher.start(prompt, model, self.system_prompt(idea, fresh=not session_id), session_id=session_id,
                                      new_session_id=None if session_id else live_id,
                                      label=f"{self.agent.name}-idea{idea['id']}")
            on_run(run)
            steps, result = self._stream(idea, run)
            session, cost = self._account(idea, result, session_id, session_cost)
            return result, steps, session, cost
        finally:
            ended = datetime.now().astimezone()
            outcome = ("failed" if result is None else result.get("subtype") if result["is_error"] else "replied")
            log_path = getattr(run, "log_path", None)
            run_log.finish(run_id, ended.isoformat(timespec="seconds"), round((ended - started).total_seconds(), 1),
                           outcome, idea.get("title"), cost, (result or {}).get("cost"),
                           self.launcher.engine.usage(session or live_id, started),
                           log_path.name if log_path else None, session_id=session)

    def _render(self, idea, designed, problems):
        """Render each screen to PNG and store it on the idea; failures become notes in the reply.
        Returns (the stored screens as the reply refers to them, keys rendered, keys of the screens that failed)."""
        refs, rendered, failed = [], set(), set()
        for screen in designed:
            self.progress.publish(idea, {"phase": "step", "text": f"Rendering the screen \u201c{screen['title']}\u201d"})
            try:
                png = self.renderer.render(screen)
            except Exception as e:
                problems.append(f"The screen \u201c{screen['title']}\u201d could not be rendered: {e}")
                failed.add(screen["key"])
                continue
            refs.append(self.client.add_screen(idea["id"], screen, png))
            rendered.add(screen["key"])
        return refs, rendered, failed

    def _add_plan(self, idea, raw, failed=frozenset(), problems=None, rendered=frozenset()):
        """(plan id, None) or (None, the problems). A plan may list the idea's screens and those rendered this turn
        (not on the idea before the reply is posted, in Gaia). Screens that failed to render this turn are accepted
        and then left out of the plan (with a note), so a failed render doesn't cost a correction round."""
        keys = {s["key"] for s in self.client.idea(idea["id"]).get("screens") or []} | set(rendered)
        try:
            body = plans.parse(raw, self.project_codes(), self._milestones_or_none, keys | set(failed))
        except ValueError as e:
            return None, str(e)
        dropped = sorted({k for i in body["issues"] for k in i["screens"] if k in failed and k not in keys})
        for issue in body["issues"]:
            issue["screens"] = [k for k in issue["screens"] if k not in dropped]
        if dropped and problems is not None:
            problems.append(f"The plan's issues won't get {', '.join(dropped)} attached (not rendered).")
        return self.client.add_plan(idea["id"], body)[0], None

    def _milestones_or_none(self, project):
        """The project's milestones, or None (not checked) when they can't be read right now."""
        if self.milestones is None:
            return None
        try:
            return self.milestones(project)
        except Exception as e:
            log(f"milestones of {project} not readable ({e}); not checked", self.agent.name)
            return None

    def _stream(self, idea, run):
        """Consume the run: publish text (batched), turns and steps as progress. Returns (steps, result)."""
        steps, result, buffer, flushed, said = [], None, [], time.monotonic(), {}

        def flush():
            if buffer:
                self.progress.publish(idea, {"phase": "text", "text": "".join(buffer)})
                buffer.clear()

        for event in run:
            if event["type"] == "text":
                buffer.append(event["text"])
                if time.monotonic() - flushed >= FLUSH_SECONDS:
                    flush()
                    flushed = time.monotonic()
                continue
            flush()
            if event["type"] == "turn":
                self.progress.publish(idea, {"phase": "turn"})
            elif event["type"] == "step":
                steps.append(event["text"])
                self.progress.publish(idea, {"phase": "step", "text": event["text"]})
            elif event["type"] == "said":
                said[event["message"]] = (said.get(event["message"], "") + "\n\n" + event["text"]).strip()
            elif event["type"] == "result":
                result = dict(event, said=list(said.values()))
        flush()
        return steps, result

    def _account(self, idea, result, session_id, session_cost):
        """Keep the session to resume and its cumulative cost; returns (session, this run's own cost)."""
        session = result.get("session_id") or session_id
        resumed = session_id is not None and session == session_id
        cost = run_log.incremental_cost(result.get("cost"), session_cost, resumed) or 0
        if result.get("cost") is not None and session:
            state.update(self.agent.name, idea["id"], session_id=session, session_cost_usd=result["cost"],
                         last_ended_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        return session, cost

    def _resume_denied(self, idea, result, steps, session, session_cost, cost, on_run):
        """Resume a turn the CLI cut off on a tool it refused (agy, headless, can't ask and stops), telling the agent
        what it may run; at most DENIED_RESUMES times. Not when the reply already holds a plan or screens (it is
        posted with a note). An empty resumed reply keeps the earlier one. -> (result, steps, session, cost)"""
        for _ in range(DENIED_RESUMES):
            note = None if result["is_error"] else self.launcher.engine.denied_retry(self.agent, result)
            answer = reply_text(result)
            if not note or not session or plans.BLOCK.search(answer) or screens.BLOCK.search(answer):
                break
            self.progress.publish(idea, {"phase": "step", "text": "A tool was refused; resuming the turn"})
            more, more_steps, session, more_cost = self._run(idea, note, session, result.get("cost") or session_cost,
                                                              on_run)
            if not more["is_error"] and not (more.get("text") or "").strip():
                more = dict(more, text=result.get("text") or "", said=(result.get("said") or []) + more["said"])
            result, steps, cost = more, steps + more_steps, cost + more_cost
        return result, steps, session, cost

    def _memory_block(self, idea, raw, result, session, steps, cost, on_run):
        """The valid memory block of the reply, or None. An invalid one gets one correction round; a failed or
        stopped round never blocks the reply (the previous state stays). -> (block, session, steps, cost)"""
        if not self.memory or raw is None:
            return None, session, steps, cost
        block, error = agent_memory.check(raw)
        if not error:
            return block, session, steps, cost
        self.progress.publish(idea, {"phase": "step", "text": "The memory block had problems; correcting it"})
        try:
            fix, fix_steps, session, fix_cost = self._run(idea, FIX_MEMORY.format(error=error), session,
                                                          result.get("cost") or 0, on_run)
        except Exception as e:
            log(f"idea #{idea['id']}: memory correction failed, state kept: {e}", self.agent.name)
            return None, session, steps, cost
        steps, cost = steps + fix_steps, cost + fix_cost
        fixed = None if fix["is_error"] else agent_memory.extract(reply_text(fix))[1]
        block, error = agent_memory.check(fixed) if fixed is not None else (None, error)
        if error:
            log(f"idea #{idea['id']}: agent-memory block unusable twice, state kept: {error}", self.agent.name)
        return block, session, steps, cost

    @staticmethod
    def _error_text(result):
        if result.get("subtype") == "stopped":
            return "Stopped."
        if result.get("subtype") == "error_max_turns":
            return "The agent ran out of turns before answering. Ask it to continue, or narrow the question."
        return f"The agent's run failed ({result.get('subtype')}): {result.get('error') or result.get('text')}"


def reply_text(result):
    """The reply: the run's final message. When the plan or screens aren't in it but in an earlier message of the
    run (the agent wrote its answer, then used a tool, then summed up), that message comes first: only blocks
    the reply holds are rendered and stored."""
    final = result.get("text") or ""
    if plans.BLOCK.search(final) or screens.BLOCK.search(final):
        return final
    earlier = [t for t in result.get("said") or [] if t.strip() != final.strip()]
    answer = next((t for t in reversed(earlier) if plans.BLOCK.search(t) or screens.BLOCK.search(t)), None)
    return f"{answer}\n\n{final}" if answer else final
