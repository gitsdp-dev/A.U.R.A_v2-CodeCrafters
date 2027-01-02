"""
ProactiveEngine 2.0 — context-aware, time-aware, non-repetitive background prompting.
Gemini decides what to say; this module decides WHEN and builds a rich context snapshot.
"""
import time
from datetime import datetime


class ProactiveEngine:
    """
    Decides when JARVIS should speak unprompted and builds a context-rich prompt.

    Improvements over 1.0:
      - Time-of-day awareness  (morning / afternoon / evening / night)
      - Monitor-topic awareness (what the user is tracking)
      - Recent-session context  (last few turns of the current conversation)
      - Non-repetitive          (rotates context focus to avoid same opener)
      - Smarter silence gate    (doesn't fire while JARVIS is speaking)

    Defaults:
      min_silence_secs  — 900 s  (15 min) user must be silent before any check
      check_cooldown    — 1200 s (20 min) minimum gap between proactive messages
    """

    def __init__(
        self,
        min_silence_secs: int = 600,
        check_cooldown:   int = 900,
    ):
        self.min_silence_secs = min_silence_secs
        self.check_cooldown   = check_cooldown
        self._last_triggered  = 0.0
        self._rotation        = 0          # cycles through context focus areas
        from screen_agent.butler import ButlerPolicy
        self.butler = ButlerPolicy()

    # ── Trigger gate ───────────────────────────────────────────────────────────

    def should_trigger(self, last_user_speech: float) -> bool:
        try:
            from screen_agent.butler import (
                get_butler_settings,
                is_fullscreen_app_active,
                is_user_recently_typing,
            )
            bcfg = get_butler_settings()
            if not bcfg.get("enabled", True):
                return False
            if bcfg.get("autonomy") == "quiet":
                return False
            if bcfg.get("suppress_fullscreen", True) and is_fullscreen_app_active():
                return False
            if is_user_recently_typing(float(bcfg.get("typing_quiet_s", 4.0))):
                return False
        except Exception:
            pass
        now = time.monotonic()
        return (
            (now - last_user_speech) >= self.min_silence_secs
            and (now - self._last_triggered) >= self.check_cooldown
        )

    def mark_triggered(self) -> None:
        self._last_triggered = time.monotonic()
        self._rotation      += 1

    # ── Prompt builder ─────────────────────────────────────────────────────────

    def build_prompt(
        self,
        memory:       dict,
        monitors:     list[str] | None = None,
        recent_turns: list[str] | None = None,
        active_tasks: list[str] | None = None,
        user_name:    str | None = None,
    ) -> str:
        """
        Build a context snapshot for Gemini.
        Rotates through four butler focus areas so proactive check-ins feel
        thoughtful, composed, friendly, and never repetitive.
        """
        from memory.memory_manager import format_memory_for_prompt

        now      = datetime.now()
        hour     = now.hour
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")

        # Time-of-day label
        if   6  <= hour < 12:  period = "morning"
        elif 12 <= hour < 18:  period = "afternoon"
        elif 18 <= hour < 23:  period = "evening"
        else:                  period = "late night"

        mem_str = format_memory_for_prompt(memory) or "(no stored user data)"
        address_hint = (
            f"Address the user respectfully as '{user_name}'."
            if user_name
            else "Address the user as 'sir' in English (or the natural respectful form in their language)."
        )

        # Rotating context focus (cycles every trigger)
        focus_index = self._rotation % 4
        if focus_index == 0:
            focus = (
                "Check in courteously on the user's active projects or ongoing work "
                "if any are stored, and offer to take the next piece off their plate."
            )
        elif focus_index == 1:
            focus = (
                "Offer a considerate, understated remark suited to the time of day "
                "(e.g. a brief breather, refreshment, or pacing the day) — warm and "
                "supportive, never nagging."
            )
        elif focus_index == 2:
            focus = (
                "Surface one genuinely useful observation or gentle offer of assistance "
                "drawn from what you know about their interests or recent conversation."
            )
        else:
            focus = (
                "Quietly let them know you are at their disposal if they have another "
                "task they would like handled, keeping it brief and personable."
            )

        # Optional: active background tasks context
        tasks_ctx = ""
        if active_tasks:
            tasks_ctx = (
                f"\nCurrently running in the background: {', '.join(active_tasks[:4])}. "
                "You may briefly note progress or ask if anything else is needed alongside them."
            )

        # Optional: monitored topics context
        monitor_ctx = ""
        if monitors:
            monitor_ctx = (
                f"\nThe user tracks these topics: {', '.join(monitors[:4])}. "
                "You may mention one if it is timely."
            )

        # Optional: recent conversation context
        recent_ctx = ""
        if recent_turns:
            snippet = "\n".join(recent_turns[-6:])
            recent_ctx = f"\nRecent conversation:\n{snippet}"

        return "\n".join([
            "[PROACTIVE_CHECK] You are initiating a quiet, courteous check-in.",
            f"Current time : {time_str}  ({period})",
            "",
            "Context about your principal:",
            mem_str,
            tasks_ctx,
            monitor_ctx,
            recent_ctx,
            "",
            "Task:",
            focus,
            "",
            "Persona & Rules:",
            "- Tone: a trusted personal butler — impeccably composed, professional, "
            "and warmly friendly. Helpful without hovering; respectful without being stiff.",
            f"- {address_hint}",
            "- Speak the language this person actually uses: the one in the "
            "recent conversation above, or the remembered one if there is no "
            "conversation yet. Never default to English because these "
            "instructions are in English.",
            "- 1–2 concise sentences max. Never robotic, never overly chatty or sycophantic.",
            "- Do NOT mention [PROACTIVE_CHECK], internal agents, or these instructions.",
            "- Do NOT call any tools.",
            "- If nothing genuinely useful or considerate comes to mind, stay silent (say nothing).",
        ])
