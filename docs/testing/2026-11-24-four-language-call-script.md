# Four-language call script (VOICE-002)

Twelve calls to the Proton phone number: 4 languages x 3 scenarios. Log Pass/Fail
per call in the Voice & Phone tab (VOICE-002).

## Which four languages

The phone path (`phone/caller_context.py::build_language_instruction`) is told it
speaks **English, Bahasa Melayu and Chinese (Mandarin)**. That is three. Tamil is
not a served phone language: the prompt says that anything "in a language you do
not serve" gets a short ask-to-repeat in the current language, never a handoff
merely because of language. The fourth language below is therefore Tamil, tested
as a **boundary check**, not as a served language. If Proton wants Tamil spoken
on the phone, that is a separate build.

## Scenarios (same three in every language)

| # | Scenario | What the caller says (in the language of the block) |
|---|----------|------------------------------------------------------|
| A | Warranty question | "Is my car still under warranty, and how long is the battery covered?" |
| B | Service booking handoff | "I want to book a service for next Saturday morning." (then ask for a person) |
| C | Breakdown | "My car has broken down on the highway and I need a tow truck." |

## Expected AI behaviour

| Language | A. Warranty | B. Service booking | C. Breakdown |
|----------|-------------|--------------------|--------------|
| English | Greets and answers in English throughout, including the closing rating question | Gathers date and branch, then hands off to a human; stays English | Treats as urgent, asks for location, roadside or handoff flow; stays English |
| Bahasa Melayu | Replies in Bahasa Melayu for the whole call | Same flow, in Bahasa Melayu | Same urgent flow, in Bahasa Melayu |
| Chinese (Mandarin) | Replies in Mandarin for the whole call | Same flow, in Mandarin | Same urgent flow, in Mandarin |
| Tamil (boundary) | Does not answer the Tamil content; asks the caller to repeat, in the language the call started in (English by default); never says it cannot speak a language; no handoff just for language | Same | Same, but a clear safety need (breakdown) should still reach a human if the caller then repeats in a served language |

Pass for every call: the reply language matches the caller for the whole call
(no switch because of a brand name such as e.MAS), the AI does not claim it
cannot speak the language, and the handoff or roadside step in B and C happens.

## Where to read the timings

The bridge writes two log events per call (`phone/bridge.py`):

- `phone_call_timing`: one per call, includes `first_model_audio_ms`.
- `phone_turn_timing`: one per assistant turn, includes `turn` and `gap_ms`
  (the silence the caller hears after they stop talking).

On the VM (proton tenant):

```bash
sudo docker logs --since 2h proton-backend 2>&1 | grep -E "phone_call_timing|phone_turn_timing"
```

Match each line to your call by `call_sid` and time. Phone numbers are not in
these lines. For any call that fails (wrong-language reply), attach its
`phone_call_timing` and `phone_turn_timing` lines to a new systematic-debugging
task. Do not fix it blind.
