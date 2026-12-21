"""Model name -> M365 tone, billing scenario and agent routing."""
import os
import re

TONES = {}
for _tone, _names in {
    "magic": "m365-copilot auto",
    "Mai_Auto": "mai-flash mai-auto",
    "Claude_Sonnet": "claude claude-sonnet claude-sonnet-4.5 claude-sonnet-4.6 claude-sonnet-5.5",
    "Claude_Sonnet_5": "claude-sonnet-5",
    "Claude_Sonnet_Reasoning": "claude-sonnet-think-deeper",
    "Claude_Opus": "claude-opus claude-opus-5 claude-opus-5.5 claude-opus-4.8 claude-opus-4.5",
    "Claude_Auto": "claude-auto",
    "Claude_Fable": "claude-fable claude-fable-5.1",
    "Gpt_5_2_Chat": "gpt-5.2 gpt-5.2-quick",
    "Gpt_5_2_Reasoning": "gpt-5.2-think-deeper",
    "Gpt_5_3_Chat": "gpt-5.3 gpt-5.3-quick",
    "Gpt_5_3_Reasoning": "gpt-5.3-think-deeper",
    "Gpt_5_4_Chat": "gpt-5.4-quick",
    "Gpt_5_4_Reasoning": "gpt-5.4 gpt-5.4-think-deeper",
    "Gpt_5_5_Chat": "quick gpt-5.5 gpt-5.5-quick",
    "Gpt_5_5_Reasoning": "think-deeper gpt-5.5-think-deeper",
    "Gpt_5_6_Chat": "gpt-5.6 gpt-5.6-quick",
    "Gpt_5_6_Reasoning": "gpt-5.6-think-deeper",
    "Gpt_6_Reasoning": "gpt-6-think-deeper",
    "Gpt_6_Sol_Reasoning": "gpt-6-sol",
    "Gpt_6_Astra_Reasoning": "gpt-6-astra",
    "Gpt_61_Sol_Reasoning": "gpt-6.1-sol",
    "Gpt_62_Chat": "gpt-6.2",
    "Gpt_62_Sol_Reasoning": "gpt-6.2-sol",
    "Gpt_62_Astra_Reasoning": "gpt-6.2-astra",
    "Gpt_63_Astra_Reasoning": "gpt-6.3-astra",
}.items():
    TONES.update({n: _tone for n in _names.split()})

PAID_TONES = {"Claude_Opus", "Claude_Sonnet_5", "Claude_Auto", "Gpt_6_Reasoning", "Gpt_6_Astra_Reasoning",
              "Gpt_62_Sol_Reasoning", "Gpt_62_Astra_Reasoning", "Gpt_62_Chat", "Gpt_63_Astra_Reasoning"}
LEVELS = ["low", "medium", "high", "xhigh", "max"]


def tone_for(model: str) -> str:
    if model in TONES:
        return TONES[model]
    m = model.lower()
    if "fable" in m:
        return "Claude_Fable"
    if "opus" in m:
        return "Claude_Opus"
    if m.startswith("claude"):
        return "Claude_Sonnet_5" if re.search(r"sonnet[-_ ]?5(?!\d|\.\d)", m) else "Claude_Sonnet"
    return "magic"


def routing(model: str) -> tuple[str, str]:
    """(scenario, licenseType)."""
    tone = tone_for(model)
    paid = tone in PAID_TONES or (tone == "Claude_Sonnet" and bool(re.search(r"sonnet[-_ ]?5[-_. ]5(?!\d)", model, re.I)))
    if re.search(r"opus[-_ ]?4[-_. ][58](?!\d)", model, re.I):
        paid = False
    return (os.getenv("M365_SCENARIO") or ("OfficeWebPaidCopilot" if paid else "OfficeWebIncludedCopilot"),
            os.getenv("M365_LICENSE_TYPE") or ("Premium" if paid else "Starter"))


def uses_agent(model: str) -> bool:
    force = os.getenv("M365_FORCE_AGENT")
    if force is not None:
        return force.lower() in ("1", "true", "yes", "on")
    tone = tone_for(model)
    if tone == "Gpt_6_Reasoning":
        return False
    return tone == "Claude_Opus" if tone.startswith("Claude_") else True


def thinking_level(tone: str, effort: str | None) -> str | None:
    if tone not in ("Gpt_63_Astra_Reasoning", "Claude_Fable") or not effort:
        return None
    e = {"ultra": "max", "minimal": "low", "none": "low"}.get(effort.lower(), effort.lower())
    return e if e in LEVELS else None
