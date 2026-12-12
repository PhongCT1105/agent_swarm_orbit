# 1. Event and simulation overview

The Systems of Intelligence / Swarm Engineering Hackathon is a one-day event at Microsoft Silicon Valley in Mountain View, California, co-hosted with Durable Intelligence and Anthropic. The challenge, Autonomous Space Program, uses a shared world called Space Race. The objective is to build an autonomous swarm that designs systems and operates a space enterprise, reaching meaningful milestones such as orbit, escape, safe return and sustained industry. The event page describes the winner as the swarm that gets furthest; detailed overall judging weights remain unconfirmed.

Think of the competition as Kerbal Space Program (flight and orbital mechanics), Factorio (industrial production), EVE Online (competitive economy) and autonomous agent infrastructure combined. These are explanatory analogies, not official descriptions.

## Event logistics

| Item | Detail |
|---|---|
| Date | Saturday, December 12, 2026 |
| Venue | Microsoft Silicon Valley, 1045 La Avenida St, Mountain View, CA |
| Attendance | Up to 200 builders, teams of up to five |
| Build window | 10:30 AM–3:00 PM PST (4.5 hours) |
| Finalists | Six teams; live demonstration and casted broadcast |
| Credits | $500 Anthropic, $500 Durable Intelligence, $200 Azure per team |
| Credentials | Event Discord: match server URL, enrollment passcode, team token and credits |

| PST | Activity |
|---|---|
| 9:30 AM | Check-in and team formation |
| 10:00 AM | Kickoff |
| 10:30 AM | Build and match start |
| 12:30 PM | Lunch |
| 3:00 PM | Submission closes; floor judging |
| 3:30 PM | Refreshments and finalist selection |
| 4:00 PM | Partner talks |
| 4:30 PM | Finalist demonstrations |
| 5:00 PM | Investor panel |
| 5:15 PM | Awards |
| 5:30 PM | Networking |

## Starting resources and time

| Parameter | Initial value |
|---|---|
| Cash | $4 million simulated USD |
| Credit line | $1 million; $2.5 million after first Earth orbit |
| Home infrastructure | One pad and 150 Mbps dish, one of 50 spaceports |
| Starter craft | Starter Lifter Mk-I, dry tanks and blank flight VM |
| Nominal LEO payload class | 13.5 tonnes |
| Clock | 1 tick per real second at normal speed; 8.64 simulated hours per tick |
| Stream history | 16 ticks retained server-side |
| Interface | REST actions plus WebSocket telemetry |
| Published API surface | 48 action types, 22 REST endpoints |

At 1×, a minute equals 21.6 simulated days; one hour equals 1,296 days (approximately 3.55 years); 4.5 hours equals 5,832 days (approximately 16 years). The last calculation assumes continuous clock operation. Check live event phase before using any remaining-time estimate. The development window is not necessarily the final scoring horizon.

All teams share the same world and compete for demand and resources. Earth is the main external supplier and buyer; off-Earth commercial infrastructure is player-created. Teams can specialize, trade and collaborate rather than individually building every capability.

Sources: [Event portal](https://mntnview-hack.durableintel.com/), [Simulation overview](https://mntnview-hack.durableintel.com/sim), [Quickstart](https://mntnview-hack.durableintel.com/quickstart).
