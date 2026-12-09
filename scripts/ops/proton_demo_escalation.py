"""Proton 17 Nov demo: escalation recipients and the pre-staged dealer ladder.

Runs INSIDE proton-backend (docker exec proton-backend python /tmp/proton_demo_escalation.py <cmd>):
  show      print routing + ladder (addresses shown as role tags, no other data)
  routing   back up, then point dept engineer / dealer petaling_jaya / PRO-NET
            central at the four Devoteam test mailboxes (see ROUTING)
  stage     back up the ladder policy, then demo timings 0.5/1/1.5/1.5 h,
            sweep every 60 s, LIVE (dry run off).  `stage --dry-run` keeps dry
            run on (rehearsal: the ladder only logs what it would send).
  restore   put the ladder policy back exactly as backed up (dry run on)
  restore-routing  put the three routing records back as backed up
  inflight  list escalated cases the ladder is tracking (id, dealer, rung, state)
Backups go to /tmp/demo_escalation_backup.json in the container; the wrapper
copies them to the VM's /backups. Only these three records and the ladder row
are touched.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys

from chatbot.features.chat.ladder_policy_db import LadderPolicyValues, build_engine, build_session_maker
from chatbot.features.chat.ladder_policy_repository import LadderPolicyRepository
from chatbot.features.chat.pic_store import DealerStore, PicStore, ProtonNetStore
from chatbot.platform.config import Settings

BACKUP = "/tmp/demo_escalation_backup.json"
F = "fauzal.atmodirono{}@devoteam.com"
K = "komang.mertayasa{}@devoteam.com"

# Fauzal = the front line who replies (in the demo: the PIC mailbox, Window B).
# Komang = management who get reminders and CCs (in the room tomorrow). His CC on
# dept engineer is his PLAIN address: replies are matched to the exact address on
# file, so this is what lets Komang send the PIC reply in segment 4.
ROUTING = {
    "pic": {"department": "engineer", "pic_email": F.format(""),
            "cc_emails": [K.format("")], "escalation_manager_email": K.format("+tier2")},
    "dealer": {"dealer": "petaling_jaya", "region": "central",
               "emails": [F.format("+cre"), F.format("+salesmgr"), K.format("+principal")],
               "contacts": {"cre": F.format("+cre"), "sales_aftersales_mgr": F.format("+salesmgr"),
                            "principal": K.format("+principal"), "owner": K.format("+owner")}},
    "pronet": {"region": "central", "area_regional_mgr": K.format("+arm"), "hod": K.format("+hod")},
}
DEMO_LADDER = {"step2_hours": 0.5, "step3_hours": 1.0, "step4_hours": 1.5, "step5_hours": 1.5,
               "scan_interval_seconds": 60}


def tag(e: str) -> str:
    e = str(e or "")
    if not e:
        return "-"
    u, _, d = e.partition("@")
    base, _, plus = u.partition("+")
    who = next((n for n in ("devotech29", "yuda", "fauzal", "komang") if base.startswith(n)), "OTHER")
    return f"{who}{'+' + plus if plus else ''}@{d}"


def load() -> dict:
    return json.load(open(BACKUP)) if os.path.exists(BACKUP) else {}


def save(data: dict) -> None:
    json.dump(data, open(BACKUP, "w"), indent=1)


async def main(cmd: str, dry: bool) -> None:
    s = Settings()
    pics, dealers, pronet = PicStore(s), DealerStore(s), ProtonNetStore(s)
    ladder = LadderPolicyRepository(build_session_maker(build_engine(s.rbac_database_url)))
    bk = load()

    if cmd == "routing":
        if "routing" not in bk:  # keep the FIRST backup: re-running never overwrites the original
            p = await pics.get("engineer")
            d = await dealers.get("petaling_jaya")
            r = await pronet.get("central")
            bk["routing"] = {"pic": dataclasses.asdict(p) if p else None,
                             "dealer": dataclasses.asdict(d) if d else None,
                             "pronet": dataclasses.asdict(r) if r else None}
            save(bk)
        old = bk["routing"]["pic"] or {}
        pr = ROUTING["pic"]
        await pics.set(pr["department"], old.get("pic_name") or "Engineer PIC", pr["pic_email"],
                       old.get("pic_whatsapp", ""), pr["cc_emails"], pr["escalation_manager_email"],
                       old.get("escalation_manager_whatsapp", ""))
        dr = ROUTING["dealer"]
        await dealers.set(dr["dealer"], dr["emails"], [], dr["contacts"], dr["region"])
        nr = ROUTING["pronet"]
        await pronet.set(nr["region"], area_regional_mgr=nr["area_regional_mgr"], hod=nr["hod"])
        print("routing written")
    elif cmd == "restore-routing":
        r = bk.get("routing") or sys.exit("no routing backup")
        if r["pic"]:
            p = r["pic"]
            await pics.set(p["department"], p["pic_name"], p["pic_email"], p["pic_whatsapp"],
                           p["cc_emails"], p["escalation_manager_email"], p["escalation_manager_whatsapp"])
        if r["dealer"]:
            d = r["dealer"]
            await dealers.set(d["dealer"], d["emails"], d["cc_emails"], d["contacts"], d["region"])
        if r["pronet"]:
            n = r["pronet"]
            await pronet.set(n["region"], area_regional_mgr=n["area_regional_mgr"], hod=n["hod"])
        print("routing restored")
    elif cmd == "stage":
        if "ladder" not in bk:
            bk["ladder"] = dataclasses.asdict(await ladder.get())
            save(bk)
        cur = dataclasses.asdict(await ladder.get())
        cur.update(DEMO_LADDER, enabled=True, dry_run=dry)
        await ladder.upsert(LadderPolicyValues(**cur))
        print("ladder staged:", "DRY RUN (rehearsal)" if dry else "LIVE")
    elif cmd == "restore":
        old = bk.get("ladder")
        if old is None:
            sys.exit("no ladder backup")
        await ladder.upsert(LadderPolicyValues(**old))
        print("ladder restored")
    elif cmd == "inflight":
        from chatbot.features.chat.escalation_ladder import describe_in_flight
        from chatbot.features.metrics.sync import fetch_conversations

        rows = await describe_in_flight(
            fetch_conversations(s), settings=s, dealer_store=dealers, policy_repo=ladder
        )
        for row in rows:
            print("CASE", row["conv_id"], "| dealer", row["dealer"], "| rung", row["rung"],
                  "| state", row["state"], "| next", row["next_step_no"],
                  "in", row["next_due_in_working_hours"], "wh")
        print(len(rows), "escalated case(s)")
        return
    elif cmd != "show":
        sys.exit(__doc__)

    p = await pics.get("engineer")
    if p:
        print("PIC engineer  | pic", tag(p.pic_email), "| cc", [tag(c) for c in p.cc_emails],
              "| tier-2", tag(p.escalation_manager_email))
    d = await dealers.get("petaling_jaya")
    if d:
        print("DEALER petaling_jaya | region", d.region, "| members", [tag(e) for e in d.emails],
              "| contacts", {k: tag(v) for k, v in d.contacts.items()})
    r = await pronet.get("central")
    if r:
        print("PRONET central | arm", tag(r.area_regional_mgr), "| hod", tag(r.hod))
    eff = await ladder.resolve(s)
    print("LADDER | enabled", eff.enabled, "| dry_run", eff.dry_run, "| scan", eff.scan_interval_seconds,
          "s | steps", eff.delay_overrides or "env defaults")


if __name__ == "__main__":
    args = sys.argv[1:] or ["show"]
    asyncio.run(main(args[0], "--dry-run" in args))
