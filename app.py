from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, time
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, Response, render_template_string, request
from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials
from twilio.rest import Client as TwilioClient
from twilio.twiml.voice_response import Gather, VoiceResponse
import dateparser

# ---------------------- config ----------------------
load_dotenv()

PORT = int(os.getenv("PORT", "8000"))

BUSINESS_TZ = ZoneInfo(os.getenv("BUSINESS_TZ", "America/New_York"))
BUSINESS_DAYS = {int(x) for x in os.getenv("BUSINESS_DAYS", "0,1,2,3,4").split(",")}
BUSINESS_START = os.getenv("BUSINESS_START_HHMM", "09:00")
BUSINESS_END = os.getenv("BUSINESS_END_HHMM", "17:00")
SLOT_MINS = int(os.getenv("SLOT_MINS", "30"))
WINDOW_DAYS = int(os.getenv("WINDOW_DAYS", "7"))

TWILIO_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM = os.getenv("TWILIO_PHONE_NUMBER", "")
STATUS_CALLBACK = os.getenv("TWILIO_STATUS_CALLBACK", "")  # e.g., https://<ngrok>/sms-status

CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID", "primary")

# demo in‑memory call state (use Redis/DB in production)
CALL_STATE: Dict[str, Dict[str, Any]] = {}

# ---------------------- helpers ----------------------
def tz_now() -> datetime:
    return datetime.now(BUSINESS_TZ)

def parse_when(text: str, base: datetime | None = None) -> datetime | None:
    base = base or tz_now()
    dt = dateparser.parse(
        text,
        settings={
            "TIMEZONE": str(BUSINESS_TZ),
            "RETURN_AS_TIMEZONE_AWARE": True,
            "PREFER_DATES_FROM": "future",
            "RELATIVE_BASE": base,
        },
    )
    if not dt:
        return None
    return dt.astimezone(BUSINESS_TZ)

def within_window(d: datetime) -> bool:
    today = tz_now().date()
    last = (tz_now() + timedelta(days=WINDOW_DAYS - 1)).date()
    return today <= d.date() <= last

def hhmm_to_time(s: str) -> time:
    h, m = map(int, s.split(":"))
    return time(h, m)

def generate_day_slots(day: datetime) -> List[datetime]:
    slots = []
    start = datetime.combine(day.date(), hhmm_to_time(BUSINESS_START), tzinfo=BUSINESS_TZ)
    end = datetime.combine(day.date(), hhmm_to_time(BUSINESS_END), tzinfo=BUSINESS_TZ)
    cur = start
    while cur < end:
        slots.append(cur)
        cur += timedelta(minutes=SLOT_MINS)
    return slots

def build_gcal() -> Any:
    creds = Credentials.from_authorized_user_file(
        "token.json", ["https://www.googleapis.com/auth/calendar"]
    )
    return build("calendar", "v3", credentials=creds, cache_discovery=False)

def gcal_busy_windows(day: datetime) -> List[tuple[datetime, datetime]]:
    service = build_gcal()
    start = datetime.combine(day.date(), hhmm_to_time(BUSINESS_START), tzinfo=BUSINESS_TZ)
    end = datetime.combine(day.date(), hhmm_to_time(BUSINESS_END), tzinfo=BUSINESS_TZ)
    body = {
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "items": [{"id": CALENDAR_ID}],
        "timeZone": str(BUSINESS_TZ),
    }
    resp = service.freebusy().query(body=body).execute()
    busy = []
    for entry in resp.get("calendars", {}).get(CALENDAR_ID, {}).get("busy", []):
        bstart = datetime.fromisoformat(entry["start"]).astimezone(BUSINESS_TZ)
        bend = datetime.fromisoformat(entry["end"]).astimezone(BUSINESS_TZ)
        busy.append((bstart, bend))
    return busy

def is_free(slot: datetime, busy: List[tuple[datetime, datetime]]) -> bool:
    end = slot + timedelta(minutes=SLOT_MINS)
    for bstart, bend in busy:
        # overlap if slot_start < busy_end and slot_end > busy_start
        if slot < bend and end > bstart:
            return False
    return True

def available_slots_on(day: datetime) -> List[datetime]:
    if day.weekday() not in BUSINESS_DAYS:
        return []
    busy = gcal_busy_windows(day)
    return [s for s in generate_day_slots(day) if is_free(s, busy)]

def nearest_slot(target: datetime, slots: List[datetime]) -> datetime | None:
    if not slots:
        return None
    candidate = min(slots, key=lambda s: abs((s - target).total_seconds()))
    if abs((candidate - target).total_seconds()) <= (SLOT_MINS * 60) / 2:
        return candidate
    return None

def fmt(dt: datetime) -> str:
    return dt.strftime("%A, %B %d at %I:%M %p")

def to_e164(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("1") and len(digits) == 11:
        return f"+{digits}"
    if len(digits) == 10:
        return f"+1{digits}"
    return f"+{digits}" if digits else ""

def send_sms(to_number: str, body: str) -> None:
    if not (TWILIO_SID and TWILIO_TOKEN and TWILIO_FROM):
        print("[sms] Missing Twilio creds or FROM number.")
        return
    try:
        client = TwilioClient(TWILIO_SID, TWILIO_TOKEN)
        msg = client.messages.create(
            from_=TWILIO_FROM,
            to=to_number,
            body=body,
            status_callback=STATUS_CALLBACK or None,
        )
        print(f"[sms] queued SID={msg.sid} status={msg.status} to={to_number}")
    except Exception as e:
        print("[sms] error:", e)

def create_event(start: datetime, name: str, appt_type: str, phone_e164: str) -> str:
    try:
        service = build_gcal()
        event = {
            "summary": f"{appt_type} — {name}",
            "description": f"Phone: {phone_e164}\nType: {appt_type}",
            "start": {"dateTime": start.isoformat(), "timeZone": str(BUSINESS_TZ)},
            "end": {
                "dateTime": (start + timedelta(minutes=SLOT_MINS)).isoformat(),
                "timeZone": str(BUSINESS_TZ),
            },
        }
        created = service.events().insert(calendarId=CALENDAR_ID, body=event).execute()
        link = created.get("htmlLink", "")
        print("[gcal] created:", link)
        return link
    except Exception as e:
        print("[gcal] error creating event:", e)
        return ""

# ---------------------- Flask app ----------------------
app = Flask(__name__)

def ask(prompt: str, action: str, hints: str | None = None) -> Response:
    vr = VoiceResponse()
    g = Gather(
        input="speech",
        action=action,
        method="POST",
        language="en-US",
        hints=hints or "",
        speech_timeout="auto",
    )
    g.say(prompt)
    vr.append(g)
    vr.redirect(action)  # fallback if no speech captured
    return Response(str(vr), mimetype="text/xml")

@app.get("/health")
def health():
    return {"ok": True, "time": tz_now().isoformat()}

@app.post("/voice")
def voice():
    call_sid = request.form.get("CallSid", "")
    CALL_STATE[call_sid] = {}
    print("[/voice] start call_sid=", call_sid)
    return ask(
        "Hello! I can help you book an appointment. May I have your full name?",
        "/gather_name",
    )

@app.post("/gather_name")
def gather_name():
    call_sid = request.form.get("CallSid", "")
    name = (request.form.get("SpeechResult") or "").strip() or "Guest"
    print("[/gather_name] name=", name)
    CALL_STATE.setdefault(call_sid, {})["name"] = name
    return ask(
        f"Thanks {name}. What type of appointment would you like to book?",
        "/gather_type",
        hints="consultation, follow up, intake, massage, haircut, cleaning, estimate, interview",
    )

@app.post("/gather_type")
def gather_type():
    call_sid = request.form.get("CallSid", "")
    appt_type = (request.form.get("SpeechResult") or "").strip() or "Appointment"
    print("[/gather_type] type=", appt_type)
    CALL_STATE.setdefault(call_sid, {})["type"] = appt_type
    return ask(
        "Great. What date and time work for you? You can say things like 'tomorrow at 2 p m' or 'next Tuesday 11 30 a m'.",
        "/gather_when",
    )

@app.post("/gather_when")
def gather_when():
    call_sid = request.form.get("CallSid", "")
    state = CALL_STATE.setdefault(call_sid, {})
    spoken = (request.form.get("SpeechResult") or "").strip()
    print("[/gather_when] heard=", spoken)
    dt = parse_when(spoken)
    vr = VoiceResponse()

    if not dt:
        return ask(
            "I didn't catch the time. Please say a date and time, like 'Friday at 3 p m'.",
            "/gather_when",
        )

    if not within_window(dt):
        vr.say(f"Sorry, I can only schedule within the next {WINDOW_DAYS} days.")
        suggestions: List[datetime] = []
        day = tz_now()
        for _ in range(WINDOW_DAYS):
            slots = available_slots_on(day)
            suggestions.extend(slots[:2])
            day += timedelta(days=1)
            if len(suggestions) >= 4:
                break
        if suggestions:
            vr.say("Here are some options.")
            for s in suggestions[:4]:
                vr.say(fmt(s))
        vr.redirect("/gather_when")
        return Response(str(vr), mimetype="text/xml")

    if dt.weekday() not in BUSINESS_DAYS:
        vr.say("We book on weekdays. Let me suggest some weekday times.")
        suggestions: List[datetime] = []
        probe = dt
        for _ in range(10):
            probe += timedelta(days=1)
            if probe.weekday() in BUSINESS_DAYS:
                suggestions = available_slots_on(probe)
                if suggestions:
                    break
        for s in suggestions[:4]:
            vr.say(fmt(s))
        vr.redirect("/gather_when")
        return Response(str(vr), mimetype="text/xml")

    day_slots = available_slots_on(dt)
    if not day_slots:
        vr.say("That day is full. Here are nearby options.")
        next_opts: List[datetime] = []
        for i in range(1, 4):
            next_opts += available_slots_on(dt + timedelta(days=i))[:2]
        for s in next_opts[:4]:
            vr.say(fmt(s))
        vr.redirect("/gather_when")
        return Response(str(vr), mimetype="text/xml")

    chosen = nearest_slot(dt, day_slots) or day_slots[0]
    state["when"] = chosen.isoformat()

    g = Gather(input="speech", action="/confirm", method="POST")
    g.say(f"I can book {fmt(chosen)}. Shall I confirm it?")
    vr.append(g)
    vr.redirect("/confirm")
    return Response(str(vr), mimetype="text/xml")

@app.post("/confirm")
def confirm():
    call_sid = request.form.get("CallSid", "")
    state = CALL_STATE.get(call_sid, {})
    spoken = (request.form.get("SpeechResult") or "").lower().strip()
    yes = any(w in (spoken or "") for w in ["yes", "yeah", "yep", "confirm"])
    print("[/confirm] confirm_heard=", spoken, " -> yes=", yes)

    vr = VoiceResponse()
    if not yes:
        vr.say("Okay, let’s try again.")
        vr.redirect("/gather_when")
        return Response(str(vr), mimetype="text/xml")

    # details for event & SMS
    name = state.get("name", "Guest")
    appt_type = state.get("type", "Appointment")
    when = datetime.fromisoformat(state["when"]).astimezone(BUSINESS_TZ)

    from_number = request.form.get("From", "")
    print("[/confirm] From (raw) =", from_number)
    e164 = to_e164(from_number)
    print("[/confirm] From (E.164) =", e164)

    event_link = create_event(when, name, appt_type, e164)
    msg = f"Confirmed: {fmt(when)} ({BUSINESS_TZ.key}) — {appt_type} for {name}. {event_link or ''}".strip()

    # if caller ID is hidden/invalid, ask for a mobile number
    if not re.fullmatch(r"\+\d{10,15}", e164):
        CALL_STATE.setdefault(call_sid, {})["pending_msg"] = msg
        return ask(
            "What mobile number should I text your confirmation to? Please say the digits including area code.",
            "/gather_phone",
        )

    send_sms(e164, msg)

    vr.say("All set. I’ve sent a confirmation text. We look forward to seeing you.")
    vr.hangup()
    CALL_STATE.pop(call_sid, None)
    return Response(str(vr), mimetype="text/xml")

@app.post("/gather_phone")
def gather_phone():
    call_sid = request.form.get("CallSid", "")
    spoken = (request.form.get("SpeechResult") or "").strip()
    print("[/gather_phone] heard=", spoken)
    e164 = to_e164(spoken)
    if not re.fullmatch(r"\+\d{10,15}", e164):
        return ask(
            "I didn't catch a valid phone number. Please say it again, including area code.",
            "/gather_phone",
        )
    body = CALL_STATE.get(call_sid, {}).pop("pending_msg", "Your appointment is confirmed.")
    send_sms(e164, body)
    vr = VoiceResponse()
    vr.say("Thanks. I’ve sent your confirmation by text. See you soon!")
    vr.hangup()
    CALL_STATE.pop(call_sid, None)
    return Response(str(vr), mimetype="text/xml")

@app.post("/sms-status")
def sms_status():
    # Twilio will POST delivery events here if TWILIO_STATUS_CALLBACK is set
    print("[/sms-status]", dict(request.form))
    return ("", 204)

# Simple admin page
@app.get("/admin/schedule")
def admin_schedule():
    service = build_gcal()
    now = tz_now()
    end = now + timedelta(days=WINDOW_DAYS)
    events = (
        service.events()
        .list(
            calendarId=CALENDAR_ID,
            timeMin=now.isoformat(),
            timeMax=end.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        )
        .execute()
        .get("items", [])
    )
    html = """
    <h1>Upcoming Appointments</h1>
    <ul>
    {% for e in events %}
      <li><b>{{e['summary']}}</b><br/>
          {{e['start']['dateTime']}} → {{e['end']['dateTime']}}<br/>
          {{e.get('description','')}}
      </li>
    {% else %}
      <li>No upcoming events.</li>
    {% endfor %}
    </ul>
    """
    return render_template_string(html, events=events)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=True)
