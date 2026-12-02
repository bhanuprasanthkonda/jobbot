---
version: 1
---
# Screening answers

> Canonical answers to the questions that show up on almost every application. The bot pastes these (lightly adapted to the company name where marked `{company}`) instead of generating them fresh — zero tokens. Only questions **not** covered here go to a model.

## Yes/no & short fields
- Are you legally authorized to work in the US? → see Profile
- Will you require sponsorship? → see Profile
- Are you 18 or older? → Yes
- Have you worked for {company} before? → No
- Do you have relatives at {company}? → No
- How did you hear about us? → "Company careers page"
- Are you willing to relocate? → see Profile
- Desired salary → see Profile
- Earliest start date → see Profile
- Years of supply chain experience → 
- Years of demand/supply planning experience → 
- Years of procurement/sourcing experience → 
- Years of logistics/operations experience → 
- Highest level of education → 
- Do you have experience with [SAP / Oracle / Kinaxis / o9 / Blue Yonder]? → (list which, honestly)

## Short paragraph answers (the bot may adapt tone, not facts)
### Why do you want to work at {company}?
(Write 3–4 sentences in my voice. The model is allowed to swap in one specific detail about the company from the posting.)


### Tell us about yourself / summary


### Describe a time you improved a supply chain process (STAR, ~120 words)


### What's your biggest strength in planning / procurement / logistics? (pick per function)
- Planning:
- Procurement:
- Logistics:

## Never answer automatically
- Anything about compensation history
- Anything requiring a document I haven't provided (transcripts, references)
- Free-text questions about the company's specific products that I haven't reviewed
