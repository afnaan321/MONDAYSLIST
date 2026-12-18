# Proposal: talent-gap alerts

**The next thing Northbeam would pay for: knowing when a target company's talent team can't block the door.**

## The problem, in Alex's words

- "Half of what I send goes to companies that filled the role last month or only hire through their own team."
- "Never the talent team. They block agencies."
- On the launch call he asked for it directly: "Can it tell me when a company's talent lead leaves?"

Parts A and B showed why it matters. Fernhill Health was worth working this week mainly because its Head of Talent left in October, so engineering is hiring without a gatekeeper. Tem, one of the strongest real accounts in A0, has an in-house tech talent lead, so its Staff ML role may be filled without any agency. Today Alex learns which of these is true by luck.

## Who uses it, and how often

Alex, Sam and Jo, every Monday, inside the list they already review. A company with a talent gap gets a line on its card ("Talent team hiring a Head of Talent since 2 Dec") and moves up the order. A company with a large, active in-house talent team gets a "check first" warning instead. There is no new screen and no new habit.

## The smallest version worth shipping

1. **Talent roles on the company's own board.** The weekly run already reads every target company's Greenhouse, Lever or Ashby board. A free keyword rule flags open roles such as Head of Talent, Talent Acquisition Lead or Technical Recruiter. A newly posted talent-lead role means the seat is empty or the team is stretched. Three or more open recruiter roles means a strong in-house team, which gets the warning.
2. **Public news.** The Exa news search the run already makes adds one more event type: "talent lead left or joined".
3. **Order and timing only.** The flag changes the score and the "why now" note for Alex. It never appears in the message. "I see your Head of Talent left" reads as surveillance.

This is about two days of work on the existing code, with no new data source or paid tool.

**Not in v1:** watching individual people's LinkedIn profiles (automated LinkedIn scraping is not allowed, and it is the wrong thing to do), Slack alerts and Bullhorn sync.

## How success is measured within 30 days (four Monday lists)

- **Coverage:** how many target companies get a flag each week. If it is zero for two weeks, the signal is too narrow.
- **Precision:** Alex marks each flag right or wrong with the review page buttons. The target is 7 in 10 judged real.
- **Usefulness:** the approval rate of flagged accounts compared with unflagged ones on the same lists.
- **Replies** are recorded but not promised. Thirty days is too short to judge reply rates, and the engagement never promises them.

## What it costs to run, and what could go wrong

**Cost.** Close to nothing. The boards are already read, and the keyword rule is free. News adds at most one extra query per company per week, which fits inside Exa's free tier for one agency. No model call is needed unless a title is ambiguous, at about a cent per posting.

**What could go wrong:**
- A recruiter posting can mean the talent team is growing, not missing. The note must say what was seen ("hiring a Head of Talent"), not what it might mean.
- A new talent lead may tighten agency rules. The flag expires after 30 days.
- A flag without a hiring-manager contact is no use. Those cards keep the "name to find" note.
- Privacy. The feature only uses job postings and news about companies, never monitoring of individuals.
