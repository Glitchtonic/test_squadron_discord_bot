# Event Coordination Tool Idea: DKP Tracker

Discord proposal, 11/2026. The block below is ready to paste into Discord. It's
under the 2,000-character limit, so it fits in one message.

See also: [[DKP_Plan_Core_Pillars]], [[DKP_System_Options]]

---

```
**Event coordination tool idea: DKP tracker**

The tool I think would help us most is a DKP (dragon kill points) tracker. It logs who shows up and tracks participation, and members spend the points they earn on loot from that event or round.

**Ready checks**
- When the event coordinator calls a ready check, anyone who doesn't hit the green check doesn't get DKP for that checkpoint
- People drop in and out, and we shouldn't pay out to people who aren't there for the important parts of the event

**Nice to have**
- Members sign up right in Discord and the roster fills itself in, so the coordinator just checks boxes
- The coordinator can add notes, like why someone lost DKP or what happened during the event
- A full log of every time points are given or taken away

**Loot auctions**
- The old-school way on big 40+ raids was an auction right on the spot
- Whatever drops that night, you bid the DKP you've earned and the highest bid takes it
- It gets logged, like "so-and-so got the Pure Carinite for 150 DKP, nobody bid higher"

**Tools already out there**
- **Raid-Helper** (https://raid-helper.dev): the one I was thinking of. Event sign-ups plus DKP, and it can auto-award points to people who signed up
- **Guild Vault**: DKP, attendance based on who's in voice, and DKP auctions
- **Vectaro Core**: DKP and attendance based on who's in voice
- I'd test these before we commit, especially to see how they handle people dropping mid-event

That's the one thing I think would help us most: something that tracks who's actually there and rewards them for showing up.
```

---

## Notes

- Raid-Helper has DKP built in (`/dkp` commands, automatic payouts, attendance
  reports). It's free, with paid tiers.
- Its automatic payout goes to people who signed up, not to people who actually
  hit the ready check. To match the ready-check idea, the coordinator would
  probably still need manual `/dkp add` commands.
