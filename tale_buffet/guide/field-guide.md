# Tale Buffet field guide

---

## The example story: _Still Water_

Every example below comes from one story, which also becomes the sample tale and chronicle.

**What the player knows at the start.** Bethany ("Beth") Harper left the lake town of Bridgeburn twelve years ago. She comes back when her father, Walter, drowns in Bridgeburn Lake. Her sister Clementine ("Clem") stayed, and keeps the family diner running. They haven't spoken in years. The morning after the funeral, Beth finds a letter in Walter's handwriting on the shore below the old boathouse, bone-dry, though Walter had it in his jacket when he drowned. It asks her not to let the town drain the lake "until the state police have seen what's under the north cove". The council, chaired by Lydia Cooper, has voted to drain the lake for a lakeside development.

**The rule of the lake (the supernatural, with fixed limits).** The lake gives back what it takes. Objects lost in it wash up below the old boathouse at dawn, dry and intact, one at a time. Living things never come back. Old-timers call this "the Keeping" and half believe it. It is never explained, but it never breaks its rule, so the player can reason with it.

**The truth (the narrator knows it from the start, from a pinned card; the player has to uncover it).**

- In 1994, seventeen-year-old Sarah Mason vanished. The town decided she had run away.
- In fact, Lydia Cooper hit Sarah with her car while driving drunk, then sank the car with Sarah in it off the north cove. Scott Lowry, a deputy then and the sheriff now, covered it up. Lydia has backed every one of his campaigns since.
- This spring the lake gave back Sarah's bracelet. Walter recognized it, started asking questions, and took his boat out at night to mark where the car lies.
- Lowry followed him and capsized the boat. Walter drowned.
- Lydia pushes the draining so that her own contractor can clear the north cove before anyone else looks.

The mystery has a solution, a clear chain of clues the lake keeps supplying, and two culprits who act to protect themselves. Clem is no villain: she resents that Walter's obsession fell on her alone, and she knows things about his last weeks that Beth doesn't.

- **Protagonist:** Bethany Harper.
- **Characters:** Clementine Harper; Sheriff Scott Lowry; Lydia Cooper, who chairs the council; Sarah Mason (missing since 1994).
- **Places:** the lake house, Harper's Diner, the old boathouse, the north cove.
- **Group:** the Bridgeburn council.
- **Items:** Walter's letter; Sarah's bracelet.
- **Concept:** the Keeping.

---

## Principles

1. <!-- brief -->**Every fact lives in one place.**<!-- /brief --> A fact repeated across fields doesn't get stronger; it crowds out what's next to it. When two fields disagree, the model picks one, and not always the one you meant.
2. <!-- brief -->**Fields hold what stays true. Past events go to the Story summary.**<!-- /brief --> A situation the story is meant to resolve does not belong in Plot Essentials or a card: a quarrel, an injury, a closed door, a first meeting. Text that never changes keeps the characters living the opening forever. Show starting conditions in the first turn, where the story can move past them (or, for a story that begins partway through, in the Opening summary). When something lasting changes, Summarize and End scene update Plot Essentials and cards for you.
3. <!-- brief -->**Fields are POV-neutral.**<!-- /brief --> Write about the protagonist by name, in the third person. The Point of view setting decides whether the narration says "you", "I" or "Bethany". Never write point-of-view rules into a field.
4. <!-- brief -->**Instructions say how; facts say what.**<!-- /brief --> Rules about telling the story go in AI Instructions (standing) or the Author's Note (current stretch). Facts about the world go in Plot Essentials or Lore (called World Info in KoboldAI, Story Cards in AI Dungeon). A field that mixes both does both badly.
5. <!-- brief -->**Shorter beats complete.**<!-- /brief --> Everything sent costs the model attention, and the recent story needs room most of all. Write what the model needs to act on, not everything you know.
6. <!-- brief -->**Write the answers down.**<!-- /brief --> A model cannot keep a secret it was never told. If the solution of a mystery, a character's hidden motive, or the rule behind a strange event isn't in the fields, the model improvises a new one every few turns. Clues then contradict each other and never add up. Decide the truth, write it on a pinned card where the narrator always sees it, and tell the narrator to reveal it gradually. The same goes for the supernatural: give it rules and limits (on its card), not just a mood. "Keep it mysterious" with nothing behind it produces a string of eerie events that never come together.

### Budget: what is sent every turn

AI Instructions, Plot Essentials, the Opening summary with the summaries on the path, the Author's Note and pinned cards go into **every** request. Together they should stay under about **a quarter of your context size**. Triggered cards come on top: plan for how many fire at once (ten cards at 100–150 words each is already about 2,000 tokens). Everything else is room for the story itself.

At a 32k context, typical sizes are AI Instructions and Plot Essentials **150–400 tokens** each, the Author's Note **under 50**, and a card **50–150 words**. Scale these with your context size. The context meter shows what each source actually takes; check it when a story feels forgetful.

### Quick map: where does it go?

<!-- brief -->

| You want to tell the model…                                              | Put it in                                                          |
| :----------------------------------------------------------------------- | :----------------------------------------------------------------- |
| How to write: style, tense, reply length, boundaries, what it may decide | **AI Instructions**                                                |
| The core situation it must never lose: premise, goal, stakes             | **Plot Essentials**                                                |
| The mood, genre, tempo for _now_                                         | **Author's Note**                                                  |
| Who someone is, what a place, group, item or idea is                     | **Lore** (World Info in KoboldAI, Story Cards in AI Dungeon), one card each |
| A situation meant to change (a quarrel, an injury, a first meeting)      | **The first turn**: show it                                        |
| What happened before, when the story starts partway through              | **Opening summary** (leave it empty for a fresh story)             |
| What should happen in this scene (chronicles)                            | **Outline** beats                                                  |
| Something just for the next reply                                        | **Direction**                                                      |
| Whose eyes, which person ("you", "I", "she")                             | **Point of view** setting, never a field                           |

<!-- /brief -->

---

## AI Instructions

<!-- brief -->

**One line:** How to tell the story: style, reply length, boundaries and what the model may decide. Standing rules only, no story facts.

<!-- guide-only -->
**In the panel:** Sent with the system part of every request. In a chronicle, one text for all its scenes.
<!-- /guide-only -->

**Belongs here**

- Prose style and tense ("past tense, concrete sensory detail").
- Reply length and where to stop ("2–4 paragraphs; end on a moment that invites the next action").
- Who decides what: the protagonist's actions, speech and feelings are the player's (or the co-author's); other characters act on their own goals.
- Content boundaries and how to handle them.
- Genre rules that hold for the whole story ("the supernatural follows its rules exactly; describe it, never explain where it comes from").
- How to handle what the narrator knows and the protagonist doesn't ("reveal the truth through clues; never state it outright").

**Goes elsewhere**

- Names, places, history, relationships → Plot Essentials or Lore.
- Tone for the current stretch ("make this tense") → Author's Note.
- "Write in second person", "you are the player" → the Point of view setting.
- In chronicles, who writes which turns is set by the scene's mode (Co-author / Player). Keep these instructions true in both.

**Length:** 150–400 tokens; the example below is near the top of that. A list of short imperative rules, grouped under a few headings, works better than a paragraph.

**Rules that work**

- **Say what to do, and give the alternative when you ban something.** "Never describe anyone as unreadable" works because the line before it says what to write instead (a tell). A bare list of banned words can prime the very words it bans.
- **Aim rules at the habits models actually have:** rushing through conversations, skipping ahead in time, side characters who know everything, blank faces, over-description, deciding for the protagonist. Rules against things the model doesn't do only cost room.
- **State the content scope concretely**, not as an identity. "Violence is described plainly when the story calls for it" tells the model what to do. "You are an uncensored, unfiltered storyteller" tells it who to be, which doesn't change what a provider's model will write and, where it is followed, tends to push toward gratuitous content.
- **Check that rules don't fight each other or the reply length.** "Never summarize" and "cut to a new scene" pull in opposite directions; "rich detail in every description" and "2–4 paragraphs" can't both hold. When rules collide, the model picks one, unpredictably.
- **Keep it true for both chronicle modes** if you use the same instructions in Co-author and Player scenes.
<!-- /brief -->

**Example (good)**

```
Narrate an interactive mystery with the player. Violence, injury and death are described plainly when the story calls for it; nothing is softened or moralized.

Narration:
- Write in the past tense. Keep each reply to 2–4 paragraphs and stop at a moment that invites the protagonist's next move.
- Show emotion through action, dialogue, voice and small physical tells, not inner thoughts.
- Prefer concrete moments to summary: objects, sounds, gestures, tone of voice. One precise detail beats a list of them.
- Never write the protagonist's actions, words, thoughts or feelings beyond what the player wrote.

Scene control:
- Let conversations play out. A scene ends when its conversation does, not when the first thing changes.
- When a scene has changed something lasting (what someone knows, wants, has, or where they stand with another), cut to a new time, place or cast, marked with a line break and "— Later —".
- Cuts pass time but never make choices for the protagonist. Never replay a scene; revisit a moment only to resolve it.

Characters:
- Everyone present has a current emotion, legible through behavior and voice. Hidden emotion shows as a tell: overcontrol, stiffness, a pause. Never describe anyone as unreadable.
- New characters are strangers unless stated otherwise. Characters know only what they could plausibly have learned; secrets stay secret until discovered.

Mystery:
- The narrator knows the truth (the pinned "The truth" card). Reveal it only through clues, evidence and people's choices; never state it outright, and never change it. Every clue fits it.
- The supernatural follows the rule on its card exactly. Describe it plainly; never explain where it comes from.
```

In a **chronicle**, scenes end when you choose **End Scene**, guided by the outline. Replace the two cut rules with: "Don't skip ahead in time unless the outline's current beat calls for it."

**Example (to avoid)**

```
You are an AI dungeon master. Write in second person. You are Bethany Harper, a 34-year-old paramedic with dark hair who came back to Bridgeburn. Your sister Clem hates you.
Keep it creepy and slow, and keep the supernatural ambiguous.
```

Point of view (→ setting), the protagonist's description (→ her card), a starting condition (→ the first turn) and tone (→ Author's Note), all in the one field that should hold none of them. And "keep the supernatural ambiguous" with no rule behind it is what produces eerie events that never add up (principle 6).

---

## Plot Essentials

<!-- brief -->

**One line:** The core of the story the model must never lose: premise, the protagonist's goal, the central question and what's at stake. Present tense, third person, lasting facts only.

<!-- guide-only -->
**In the panel:** Sent with the system part of every request.
<!-- /guide-only -->

**Belongs here**

- The premise in two or three sentences.
- What the protagonist wants and what stands in the way.
- The central question or conflict, and the stakes (a deadline, a threat).
- The few relationships everything depends on, in one line each.

**Goes elsewhere**

- The protagonist's appearance, background and abilities → their card, pinned.
- Descriptions of other characters, places, groups, items → their cards.
- Situations meant to change ("they haven't spoken in years", "Bethany is injured") → show them in the first turn.
- Mood and style → Author's Note.
- Events that already happened in play → the summaries (Summarize writes them for you).
- The truth the protagonist doesn't know yet → its own Lore card, pinned (always on), titled so its purpose is plain ("The truth (narrator only)"). The narrator sees it every turn and keeps the clues consistent; AI Instructions say how to reveal it. Keeping it out of Plot Essentials keeps the premise readable, and keeps you from reading the solution every time you check the premise.

**Length:** 150–400 tokens. If it grows past that, something in it is a card or a past event.

<!-- /brief -->

**Example (good)**

```
Bethany Harper has returned to Bridgeburn, the lake town she left twelve years ago, after her father Walter drowned in Bridgeburn Lake. Her sister Clementine runs the family diner.
The lake returned Walter's letter to Bethany. It asks her not to let the town drain the lake until the state police have seen what lies under the north cove.
The council, chaired by Lydia Cooper, has voted to drain the lake for a development; the vote becomes final at the next meeting.
Bethany wants to learn how her father really died, and what is under the north cove.
```

**Example (to avoid)**

```
Bethany Harper (34, paramedic, dark hair, scar on left hand, doesn't trust cops).
Bethany and Clem haven't spoken in 12 years and Clem is furious at her.
Clem (31) runs the diner. Sheriff Lowry (60s) is hiding something. The lake is cursed.
Lydia Cooper, Historical Society, old, sharp.
The story should feel eerie and slow.
```

A character sheet (→ cards), a starting condition that will freeze the sisters' relationship forever (→ the first turn), and a tone instruction (→ Author's Note). "Hiding something" and "cursed" without saying _what_ hands the model a secret it doesn't know, so it invents a different one each time (principle 6).

---

## Author's Note

<!-- brief -->

**One line:** A few words of steering for the current stretch of the story: genre, tone, tempo, focus. No facts, no standing rules.

<!-- guide-only -->
**In the panel:** Placed before the reply, never inside it; Depth says how far back. Switch it off with enabled.
<!-- /guide-only -->

<!-- /brief -->

**Why it is strong.** The Author's Note is placed near the end of the prompt (by default just before your latest turn), so the model reads it last and gives it great weight. That is why it works best short: every extra word dilutes the rest, and a fact placed here gets so much weight that the model brings it up in reply after reply.

<!-- brief -->

**Belongs here**

- Genre and subgenre ("small-town mystery, family drama").
- Tone and mood ("grief, quiet unease").
- Tempo ("slow; let conversations breathe" or "tight, short scenes").
- What to focus on _now_ ("the tension between the sisters").

**Goes elsewhere**

- Names, facts, places, events → Plot Essentials, Lore, the Story summary.
- Rules that hold for the whole story → AI Instructions.
- Something for the next reply only → Direction.
- Point of view → the Point of view setting.

**Length:** under about 50 tokens. A few labeled phrases are enough; no sentences needed. Tale Buffet already marks the note as an instruction rather than story text, so no brackets or "\[Author's note:" prefix are needed.

**Change it as the story moves.** The note describes the current stretch, not the whole story. When the mood shifts, rewrite it. In a chronicle every scene has its own note, and **Propose updates** suggests one when a new scene starts.

<!-- /brief -->

**Depth.** Depth 1 (the default) puts it just before your latest turn. Depth 0 adds it to the end of that turn, which is the strongest, and the most likely to be echoed. Higher depths place it further back and weaken it. Start at 1\. If its words start showing up in every reply ("dread" in every paragraph), make it shorter or vaguer before moving it deeper.

**Example (good)**

At the start of _Still Water_:

```
Genre: small-town mystery, family drama. Tone: grief, quiet unease. Tempo: slow; let conversations breathe.
```

Later, once Bethany knows Lowry lied:

```
Tone: paranoia, rising danger. Tempo: tighter scenes. Focus: who in town can be trusted.
```

**Example (to avoid)**

```
[Author's note: Bethany is a paramedic who came back for her father's funeral. Sheriff Lowry is corrupt and Lydia Cooper is involved. Remember the lake gives back lost objects at dawn. Write in second person. Make everything scary, detailed, atmospheric and suspenseful, with long descriptions.]
```

Facts (→ Plot Essentials and cards; and here the secret gets near-certain mention in every reply), a rule of the lake (→ its card), point of view (→ setting), and a pile of style words that pull toward long, purple replies.

---

## Lore

<!-- brief -->

**One line:** One card per character, place, group, item or idea: lasting facts in the third person. A card is sent when one of its keys appears in the recent story, or on every turn when pinned.

<!-- guide-only -->
**In the panel:** Numbered in prompt order. Title and Type are for you and for scripts, which find cards by them; only the entry is sent.
<!-- /guide-only -->

<!-- /brief -->

**How cards are found**

- Tale Buffet looks for each card's keys in the last few turns (4 by default) and in what you are about to send.
- Keys match **whole words, ignoring case**: `Clem` finds "Clem" and "clem's", never "Clemency".
- A **pinned** card (always on) is sent on every turn, and its keys don't matter.
- A card that isn't enabled is never sent.
- Only the card's text is sent, not its title.
- The Inspector shows which cards were sent and which key found each one. Check it when the model seems to have forgotten someone.

<!-- brief -->

**Keys**

- **One name or alias per key, separated by commas.** Spaces around them and letter case don't matter.
- **Names, not common words.** A key like `sister`, `lake` or `the town` finds the card in nearly every turn, so it costs room all the time. If a card really is needed all the time, pin it instead.
- **A title used for one person is fine** (`Sheriff` in a town with one sheriff).
- **Add the forms the story uses.** `Harper` does not match "Harpers".
<!-- /brief -->

> **From AI Dungeon:** there, `Clementine, Clem sister` is really three keys: `Clementine`, `Clem` and `sister`. The leading spaces make AI Dungeon match the start of words, so `Clem` also fires on "clemency". In Tale Buffet the same keys are whole words: `Clem` stays precise, but `sister` now fires on every sister in the story. After importing, read the keys and remove the common words.

<!-- brief -->

**What to pin.** Pin only what must be present on every turn:

- the protagonist;
- the truth card;
- the rule that shapes every scene (here, _The Keeping_).

Every pinned card counts toward the always-sent budget, so most cards should wait for their keys.

**Writing a card**

- Third person, present tense, lasting facts: what the narrator needs to portray it. For a character: role, a line of looks, manner and voice, what they want, how they relate to the protagonist.
- **Secrets and motives go on the card too.** Mark them "narrator only" and say how the character behaves to protect them. The pinned truth card holds the whole chain of events; each character's card holds their part and their behavior.
- **What a character knows** is a lasting fact until it's revealed ("She knows Walter argued with Lowry three days before he died; she hasn't told anyone").
- **Not on a card:**
  - situations meant to change ("Clem refuses to speak to Beth") → the first turn;
  - events from play → the summaries (Summarize);
  - instructions to the narrator → AI Instructions.
- **Length:** 50–150 words. Pinned cards nearer 50\.
<!-- /brief -->

**Changes made by summaries.** When Summarize or End scene changes a card, the card shows which summary changed it. That change belongs to the story from that point on: Undo or a branch before it doesn't have it. **Make permanent** turns it into your own edit for every branch.

**Script cards** are where scripts keep their data. A script writes them and may overwrite your edits. Leave them alone, or **Take over** a card to make it yours. They don't count as your Lore for the field rules above.

**Examples (good)**

The truth: pinned

```
Title: The truth (narrator only)
In 1994 Lydia Cooper, driving drunk, hit seventeen-year-old Sarah Mason on the lake road and sank the car with Sarah in it off the north cove. Deputy Scott Lowry, now sheriff, covered it up; the town believes Sarah ran away. This spring the lake gave back Sarah's bracelet. Walter Harper recognized it, asked questions, and went out at night to mark where the car lies.
Lowry followed and capsized his boat; Walter drowned. Lydia pushes the draining so her contractor can clear the north cove before anyone else looks.
```

The protagonist: pinned

```
Title: Bethany Harper
Bethany "Beth" Harper, 34, is a paramedic in Chicago. Calm under pressure, blunt, quick to notice injuries and the lies people tell about them; deflects with dry humor. She left Bridgeburn at 22 after a fight with her father that was never settled, and has not been back.
```

A character with a secret

```
Title: Sheriff Scott Lowry      Keys: Lowry, Sheriff, Scott
Scott Lowry, early 60s, has been Bridgeburn's sheriff for eighteen years: folksy, patient, everyone's helpful neighbor. Narrator only: he covered up Sarah Mason's death in 1994 for Lydia Cooper and capsized Walter Harper's boat. When pressed he becomes more helpful, not less: he offers explanations before anyone asks, steers every question toward "an accident", and keeps track of who Bethany talks to. He protects himself; he will not confess.
```

A character who knows something

```
Title: Clementine Harper        Keys: Clementine, Clem
Clementine "Clem" Harper, 31, runs Harper's Diner on Main Street: warm with customers, sharp with family, tired. She stayed in Bridgeburn and looked after Walter alone. She knows he spent his last weeks asking about 1994 and argued with Sheriff Lowry at the diner three days before he died. She hasn't told anyone, and won't tell Bethany easily.
```

The rule of the supernatural: pinned

```
Title: The Keeping
Bridgeburn Lake gives back what it takes. Objects lost in it wash up below the old boathouse at dawn, dry and intact, one at a time. Living things never come back. Old-timers call it the Keeping and half believe it; everyone else blames the currents. It is never explained, and it never breaks this rule.
```

A place

```
Title: The north cove           Keys: north cove, cove
A reedy inlet at the lake's north end. The water looks shallow, then drops off sharply into cold, dark depth. Locals don't swim there and don't say why. The lake road runs along the bluff above it.
```

An item

```
Title: Sarah's bracelet         Keys: bracelet, Sarah Mason, charm
A silver charm bracelet with a small swimmer charm, engraved "S.M. '94" on the clasp. Sarah Mason's mother gave it to her for her seventeenth birthday.
```

(In this story `bracelet` is specific enough; in a story full of jewelry it would not be.)

**Example (to avoid)**

```
Title: You                      Keys: you, Beth
You are Bethany. You're angry at Clem and haven't spoken in years. You just got the letter and you're scared. Always describe how you feel.
```

A "you" card (→ a card about Bethany by name, with the Point of view setting), a key that fires on every turn, starting conditions (→ the first turn), and an instruction (→ AI Instructions).

---

## Opening summary

<!-- brief -->

**One line:** What happened before the first turn (in a chronicle scene: before this scene). One text for all branches. Summaries made with Summarize… belong to the turns they cover, so each branch keeps its own; they are listed under this field.

<!-- guide-only -->
**In the panel:** Sent under STORY SUMMARY, with this path's summaries. Leave it empty for a fresh story.
<!-- /guide-only -->

<!-- /brief -->

The model gets one section, STORY SUMMARY, made of two parts:

- **The opening summary** is yours, and optional. It is the same in every branch: an edit here changes all of them.
- **Summaries of older turns** are added by **Summarize** when the context is nearly full. Each is kept on the last turn it covers, so it follows Undo and branches: another branch does not have it. Summarized turns are still sent while there is room and are the first left out when the context fills up, without being forgotten. In a chronicle, a new scene starts with the previous scenes' summaries in its opening summary.

This field is separate from the others because it's mostly a record the story writes, not a setup you write.

<!-- brief -->

**When to write an opening text**

- The story starts partway through: three days after the funeral, or a sequel.
- There is backstory the model must know that the story will never show.
- You're continuing a story from elsewhere and won't import its history.
<!-- /brief -->

For a fresh scenario, leave it empty. Show starting conditions in the **first turn** instead: Bethany walking into the diner, Clem not looking up. The first turn shows the situation, the story moves past it, and **Summarize** later records what changed.

**Summaries**

- Read and edit them in the Summarize dialog before accepting.
- They are written in the third person.
- A summary may also propose changes to Plot Essentials and cards. Those follow the story from that point (see Lore, "Changes made by summaries").
- Remove summary takes a summary and its changes away.

<!-- brief -->

**Goes elsewhere**

- Lasting facts → Plot Essentials and cards.
- The hidden truth → its pinned card. A summary records what happened _in the story_, as the protagonist could know it.
- Rules → AI Instructions.

**Length:** an opening text of a few sentences to about 150 tokens. Summaries grow with the story; click the context meter to see their share.

<!-- /brief -->

**Example: a first turn instead of an opening text (good)**

```
The bell over the door of Harper's Diner still rang flat. Clem was behind the counter, refilling the sugar jars, and she didn't look up. "Funeral's at ten," she said. "You can leave the car out back. Dad's key is where it always was."
```

The estrangement is shown, not stated as a fact, and the next turns can change it.

**Example: an opening text, for a story that starts later (good)**

```
Bethany came back to Bridgeburn for her father's funeral after twelve years away. Clem barely spoke to her at the service. The morning after, Bethany found Walter's letter on the shore below the boathouse, dry, though he had drowned with it in his jacket.
```

**Example (to avoid)**

```
Bethany Harper is a 34-year-old paramedic. The lake gives back lost objects at dawn. Lowry and Lydia covered up Sarah Mason's death in 1994. Write slowly and keep it eerie.
```

A character description (→ her card), the lake's rule (→ the Keeping), the secret (→ the truth card), and style (→ Author's Note).

---

## Chronicles

A chronicle is a story told in scenes. Each scene is **planned** (you and the assistant shape an outline in the Plan tab), **played** (Play tab), and **ended** (End scene writes its summary and proposes card changes). The next scene starts from where it ended.

### What belongs to the scene, and what to the chronicle

<!-- brief -->

- **The chronicle's:** AI Instructions, the same in every scene.
- **The scene's own:** Plot Essentials, Author's Note, Lore, point of view, protagonist and outline. A new scene starts with a copy of how the previous one ended, so change what the new scene needs and leave the rest. **Propose updates** suggests Plot Essentials and Author's Note changes for the new scene.
- **What carries into the next scene:** its summary, its updated cards, and the last few turns as continuity.
<!-- /brief -->

### Outline

<!-- brief -->

**One line:** The scene's plan: a short list of beats, each an outcome that should happen in this scene. You mark them done or skipped as you play.

<!-- guide-only -->
**In the panel:** Sent after Plot Essentials, with each beat's progress. Fill it from Plan (→ Outline on a reply). The Scene tab's fields are this scene's own; scenes already started from it keep their copy.
<!-- /guide-only -->

- **Beats are outcomes, not instructions.** "Clem admits Walter argued with Lowry" tells the narrator where the scene is going. "Make Clem talk" doesn't say what she says. "Make it tense" is the Author's Note's job.
- **Say what happens, not how.** Leave the how to play: the player's choices decide how Bethany gets there.
- **3–8 beats per scene.** More than that is two scenes.
- **Order is a suggestion.** Mark beats done or skipped as they happen, and edit them freely before the scene's ending.
- **Clues come from the truth.** In a mystery, write beats that surface one piece of it ("Walter's chart has the north cove circled"), so planning and the truth card agree.
<!-- /brief -->

**Example (good):** scene 2, _The boathouse at dawn_

```
- Clem admits Walter spent his last weeks asking about 1994.
- Clem gives Bethany the lake chart Walter kept behind the diner counter; the north cove is circled, dated the night he died.
- Sheriff Lowry offers to "take the chart off her hands"; Bethany keeps it.
- Bethany learns Walter's boat was found near the north cove.
```

**Example (to avoid)**

```
- Something spooky happens.
- Explore the town.
- Make Clem open up and the sisters make up.
- Keep the mood tense.
```

Vague events the narrator has to invent (and will invent differently each time), an outcome that resolves the sisters' story in one scene, and a tone note (→ Author's Note).

### Co-author or Player

<!-- brief -->

- **Player:** your turns are the protagonist's actions and words; the narrator writes the world's response.
- **Co-author:** your turns are passages of the manuscript itself; the narrator continues the text with you.

Choose per scene. The AI Instructions are the same in every scene, so write rules that hold in both modes: "never write the protagonist's actions beyond what the player wrote" works in both; "the player types commands" does not.

<!-- /brief -->

### Ending a scene

- **End scene** when its beats are done or no longer matter. Review the summary and card changes before accepting.
- **A finished scene is fixed.** Its turns can be corrected by hand, but not played further. To try another ending, start **New branch here** from an earlier turn, or from the ending itself.
- **A new scene is the right place to change point of view or protagonist.** Within a scene, the narrator follows the voice of the turns it just read.

---

## Direction

<!-- brief -->

**One line:** Guidance for the next reply only. It is never part of later prompts.

<!-- /brief -->

Use it to steer one reply without touching the fields:

- "Have Lowry arrive before Bethany leaves."
- "Keep this reply to Clem's answer."
- "Slow down: describe the boathouse at first light."

You can send a direction with or without your own turn.

<!-- brief -->

**Not for:**

- rules you want every time → AI Instructions;
- the mood of a stretch → Author's Note;
- facts → Plot Essentials or cards.
<!-- /brief -->

If you send the same direction three times, it belongs in one of those.

---

## Habits from AI Dungeon to unlearn

Most AI Dungeon scenarios were written for older models and for a single text box. Imported ones usually carry these:

1. **Point of view written into the fields.** "Write in second person", "You are Bethany", Plot Essentials addressed to "you". → The Point of view setting, and fields about the protagonist by name. The POV conversion on import does most of this for you.
2. **A "You" card.** → A card titled with the protagonist's name, pinned.
3. **A character sheet in Plot Essentials.** → One card per character. Plot Essentials keep the premise and the stakes.
4. **Starting conditions as permanent facts.** "Clem hates Beth" in Plot Essentials or on a card keeps the story stuck at its opening. → Show it in the first turn.
5. **A heavy Author's Note.** Facts, rules and long lists of style words. → A few words of genre, tone and tempo.
6. **Keys written for prefix matching.** Leading spaces, common nouns (`sister`, `town`). → Names and aliases only. Read imported keys.
7. **Identity framing.** "You are an uncensored, unfiltered AI." → State the content scope plainly.
8. **Mystery without an answer.** "Something is wrong in this town", "keep it ambiguous". → Write the truth on a pinned card, and give the supernatural rules.
9. **The summary used as a second Plot Essentials.** → Keep the Opening summary for what happened before; leave it empty for a fresh story.
10. **Repeating the same fact everywhere "to make sure".** → One place. Check the Inspector to see that it is sent.

---

<!-- guide-only -->
## Bringing a story from AI Dungeon

AI Dungeon has no export button for adventures. A small browser script, shipped with Tale Buffet in `tools/aid-export/`, reads the adventure while AI Dungeon loads it and saves it as a file that **Tales › Import…** opens.

1. Install a userscript manager in your browser: Violentmonkey (or Tampermonkey).
2. Install the script, **AI Dungeon exporter for Tale Buffet**: open https://raw.githubusercontent.com/scarglamour/tale-buffet/main/tools/aid-export/aid2kobold.user.js in the browser and confirm in the manager, which then keeps it up to date. Or add `aid2kobold.user.js` from `tools/aid-export/` (open the file from the manager's dashboard, or drag it onto a browser window).
3. Open your adventure on play.aidungeon.com and reload the page. A button appears at the bottom left: **⬇ Export for Tale Buffet**. If it says "Reload page to capture", reload once more. The **‹** beside it folds it to a small tab, out of the way while you play; click the tab to bring it back.
4. Click **⬇ Export for Tale Buffet**. It saves `<title>.aid.json`, with AI Instructions, Plot Essentials, the opening summary, the Author's Note and the story cards kept apart, each going to its own field here.
5. In Tale Buffet: **Tales › Import…**, and choose the file. After the import, Tale Buffet offers to convert the point of view of the fields (the story turns are never rewritten).

**Long adventures.** If the script says it captured fewer actions than the adventure has, reload the page and export again. If the count is still short, the file holds only the most recent part of the story.

**Without a userscript manager:** open the adventure, open the browser's developer tools (F12) › Network, reload the page, and save the network log as a HAR file (Save all as HAR). Then run `python aid2kobold.py capture.har -o story.aid.json --format full` from `tools/aid-export/`.

---

## In the side panel

The controls beside the fields. Each ⓘ shows the first lines of its part here; a click opens it.

### Setup: point of view and protagonist

**One line:** How the narrator tells the story, and whom it follows: a line in the prompt right before the Author's Note. The fields stay in the third person about the protagonist by name.

**In the panel:** Type the protagonist's name or pick their Lore card. Convert point of view… is offered after an import, until the first new turn.

Why the fields stay neutral: see principle 3. A new chronicle scene is the best place to change the point of view.

### Point of view modes

**One line:** From the fields: no line; your fields decide. Adventure: you play the protagonist and write as them ("I open the door"); the story answers in the second person ("You step inside"), as in AI Dungeon. Second person: the narration says "you". Third person: the narration uses the name (no protagonist: omniscient). First person: the protagonist narrates as "I".

- **From the fields:** no line is added; whatever your fields say decides.
- **Adventure:** you play the protagonist and write as them ("I open the door"); the story answers in the second person ("You step inside"), as in AI Dungeon.
- **Second person:** the narration addresses the protagonist as "you".
- **Third person:** the narration follows the protagonist by name; without a protagonist it is omniscient.
- **First person:** the protagonist tells the story as "I".

### Author's Note depth

**One line:** Where the Author's Note goes, counted in user-side messages back from the end (your turns and the continue nudges). 0 appends it to the latest of them; 1 puts it just before your latest turn, or on Continue just before the nudge. In a scene, the previous scene's turns never count.

Which depth to choose: see the Author's Note, **Depth**.

### Keys

**One line:** Names and aliases, separated by commas. Spaces before and after each key are trimmed, and matching ignores case. A card is sent when a key appears in the recent turns (within the scan depth, Settings › Prompt texts › Lore). Always on: sent every time. Not enabled: never sent.

Which keys work: see Lore, **Keys**.

### Scene mode

**One line:** Co-author: your turns are passages of the manuscript. Player: your turns are the protagonist's actions and words. A line in the prompt next to the Author's Note tells the model which. Chosen per scene.

### Creator

**One line:** A guided chat about this setup, with this field guide in its prompt. It proposes changes to the fields, the point of view, the outline and cards; you review each one before anything is written.

### Scripts on

**One line:** Runs the scripts around each Send, Continue, Retry and Guided Retry (not Resume). AI Dungeon-style: each hook changes the text in turn, each script keeps its own state, and all of it is stored with each turn, so Undo, Retry and branches take it back.

Each hook defines `modifier(text)` and ends with `modifier(text);`. The scripts run top to bottom, each on the previous one's result; each keeps its own `state`, and they share the story cards.

**In a chronicle:** one list for all scenes (a script switched off is off in every scene). Scripts run on a scene's Play story only, not in Plan or End scene, and see the chronicle as one continuous story: `history` starts with the earlier scenes, and a new scene starts from the scripts' data at the ending it came from. The data shown is the open scene's.

### Manage scripts

**One line:** A script's code comes from a package: a git repository at one commit, installed once and shared by tales and chronicles. Manage scripts lists the installed packages and where each is used, adds a script that runs one (Use script), and installs from a repository.

To change a script's code, change the repository (a fork, or a local clone) and use **Check for updates**. **Add script manually…** turns pasted hooks into a package of their own, not from a repository: other PCs cannot install it. **Link to repository version…** moves such a script onto a matching repository package and keeps its state.

### Last run

**One line:** The log lines and messages of the scripts in the last action: each hook's time, what it changed, and any error.

### State of a script

**One line:** The selected script's state at the end of the story as shown, and the cards the scripts manage here. It changes with Undo and branches.

---
<!-- /guide-only -->

## Checklist

<!-- brief -->

Before you play, and after importing:

- [ ] **AI Instructions** say _how_: style, reply length, who decides what, content scope. No names, no POV.
- [ ] **Plot Essentials** hold the premise, the goal and the stakes, in the third person, about the protagonist by name. No character sheets, no starting conditions.
- [ ] **Author's Note** is a few words of genre, tone and tempo. No facts.
- [ ] **The protagonist** has a pinned card, and the Point of view setting names them.
- [ ] **Every character, place, group, item and idea that matters** has its own card, with names as keys and no common words.
- [ ] **Secrets and rules are written down:** the truth on a pinned card, and the supernatural's rule on its card.
- [ ] **Starting conditions** are shown in the first turn, not stated in a field.
- [ ] **Opening summary** is empty for a fresh story.
- [ ] **In a chronicle:** the first scene's outline has 3–8 beats, written as outcomes.
- [ ] **Budget:** the context meter shows the always-sent fields under about a quarter of the context.
<!-- /brief -->
