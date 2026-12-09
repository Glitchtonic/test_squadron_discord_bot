# DKP System Options Guide

Transparent & Fair Reward Distribution for Yellowjackets

---

## DKP System Architectures

### Pure DKP (Traditional)

Earn points, spend points in an auction or fixed-price system. Simple ledger tracking.

| Pros | Cons |
|------|------|
| Easy to understand | Favors veterans with stockpiles |
| Complete transparency | Inflation over time if not managed |
| Players control their own destiny | Can create hoarding behavior |
| Proven system from decades of MMO guilds | New members feel behind from day one |

### Zero-Sum DKP

When someone spends points, those points get redistributed to everyone else present at that op.

| Pros | Cons |
|------|------|
| Self-balancing economy | Math gets complicated fast |
| No inflation | Punishes spending — people sit on points |
| Rewards consistent attendance | Harder to explain to new members |
| Gap between vets and newbies shrinks naturally | Requires tooling to calculate properly |

### EPGP (Effort Points / Gear Points)

Two separate tracks: EP for earning (attendance, contribution), GP for spending. Priority = EP ÷ GP ratio.

| Pros | Cons |
|------|------|
| Spending improves your ratio over time | More complex to track |
| Naturally anti-hoarding | Requires decay on both values |
| New members competitive quickly | "Gaming the ratio" becomes a thing |
| Rewards active earners, not just savers | Needs a bot or solid spreadsheet work |

### Loot Council (Hybrid)

Leadership decides distribution, but DKP serves as one input among several (role need, attendance, attitude).

| Pros | Cons |
|------|------|
| Most flexible | Perception of favoritism |
| Can factor in intangibles | Requires trusted leadership |
| Prevents "wrong person wins" scenarios | Less transparent by nature |
| Good for org-critical assets | More admin overhead |

### Rolling / Need-Before-Greed + DKP Tiebreaker

Standard rolls for loot, DKP only breaks ties or is used for high-value items.

| Pros | Cons |
|------|------|
| Feels fair in the moment | DKP becomes less meaningful |
| Low admin burden | Attendance incentive weakened |
| RNG keeps things exciting | Long-term contributors not rewarded proportionally |
| Easy to run | Can feel random/frustrating |

### Bid-Based DKP

Members bid what they want to pay. Highest bid wins.

| Pros | Cons |
|------|------|
| Market determines value | Rich get richer problem |
| Creates engagement and stakes | Can create bad blood over bidding wars |
| No fixed prices to maintain | New members priced out |
| Players assign their own priority | Requires bid tracking infrastructure |

### Fixed-Price DKP

Set costs for item tiers. First qualified member to claim at that price wins (or priority queue).

| Pros | Cons |
|------|------|
| Predictable, easy to budget | Prices need constant rebalancing |
| No bidding drama | Doesn't reflect true demand |
| Faster distribution | Race to claim can favor timezone/availability |
| Clear expectations | Less exciting |

---

## Earning Mechanisms

### Flat Attendance

Everyone gets the same points for showing up.

| Pros | Cons |
|------|------|
| Simple and equal | Doesn't reward performance |
| No arguments about who contributed more | Warm bodies get same as MVPs |
| Encourages showing up | Can breed resentment from high performers |

### Time-Based

Points accrue per hour/interval during ops.

| Pros | Cons |
|------|------|
| Rewards commitment | Punishes efficient ops |
| Discourages early departure | Admin needs to track duration |
| Scales with op length | Can incentivize dragging things out |

### Role/Task Bonuses

Extra points for filling critical roles (command, logi, scout, etc.).

| Pros | Cons |
|------|------|
| Fills hard-to-staff roles | Can feel unfair to combat pilots |
| Recognizes specialized contributions | Role assignments become political |
| Flexible to org needs | Requires clear role definitions |

### Performance Bonuses

Points for kills, objectives, callouts, etc.

| Pros | Cons |
|------|------|
| Rewards skill and effort | Metrics hard to track fairly |
| Creates competitive energy | Kill-stealing, stat-padding behavior |
| Top performers feel valued | Subjective without good tooling |
| | Support roles get shafted |

### Contribution Points (Non-Op)

Points for recruitment, training, content creation, admin work.

| Pros | Cons |
|------|------|
| Rewards org builders | Easy to abuse without oversight |
| Values non-combat roles | Hard to quantify fairly |
| Keeps people engaged between ops | Can create point farming |

---

## Anti-Abuse / Fairness Mechanisms

### Point Decay

Balances decrease over time (weekly/monthly percentage).

| Pros | Cons |
|------|------|
| Prevents indefinite hoarding | Punishes people who take breaks |
| Keeps economy active | Feels bad to "lose" points |
| Levels playing field over time | Requires tuning to get rate right |

### Hard Cap

Maximum point balance.

| Pros | Cons |
|------|------|
| Simple hoarding prevention | Vets stop caring once capped |
| Everyone knows the ceiling | Doesn't solve new member gap |
| Easy to implement | Can disincentivize attendance at cap |

### Attendance Minimums

Must attend X ops per month to spend.

| Pros | Cons |
|------|------|
| Ensures active members get priority | Punishes real-life conflicts |
| Discourages loot-and-leave | Tracking adds admin work |
| Builds culture of participation | Can feel punitive |

### New Member Accelerators

Bonus earning rate or sign-on bonus for first 30-60 days.

| Pros | Cons |
|------|------|
| Gets new members competitive fast | Vets may feel it's unfair |
| Improves retention | Can be gamed by alts |
| Shows investment in growth | Needs clear sunset rules |

---

## Distribution Methods

### Open Auction

Real-time bidding, highest wins.

| Pros | Cons |
|------|------|
| Exciting, creates engagement | Can create drama |
| True market value discovered | Time-consuming |
| Transparent | Favors those with more points |

### Silent Bid

Submit bids privately, highest wins, winner pays their bid.

| Pros | Cons |
|------|------|
| No social pressure | Less exciting |
| Prevents bid manipulation | Requires collection period |
| Fairer for shy members | Still favors deep pockets |

### Vickrey Auction (Second-Price)

Highest bid wins but pays the second-highest bid amount.

| Pros | Cons |
|------|------|
| Encourages honest bidding | Confusing to explain |
| No bid-shading strategy | Feels weird paying less than you bid |
| Game-theory optimal | Requires trust in the system |

### Priority Queue

Sorted by DKP balance. Highest gets first pick at fixed price.

| Pros | Cons |
|------|------|
| Fast, decisive | Rich stay rich |
| Clear pecking order | Less agency for lower ranks |
| No bidding overhead | Can feel demoralizing |

---

## Implementation Notes

Key decisions to make before launch:

1. **Primary use case:** What are members spending points on? (loot, event slots, org assets)
2. **Tracking infrastructure:** Spreadsheet, Discord bot, or dedicated web app?
3. **Transparency level:** Public leaderboard? Full transaction logs? Audit rights?
4. **Economy tuning:** Start conservative with earning rates — easier to add points than remove them.
5. **Dispute resolution:** Who has final say on edge cases? Document this upfront.
