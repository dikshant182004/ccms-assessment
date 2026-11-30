# E-filing router: unlabelled review report

- 500 unlabelled filings scored.
- state respondent: **267** (53.4%)
- department resolved by rules: 267; by ML: 0
- flagged for human review: **0**

These are PREDICTIONS, not verified ground truth (we hold no labels for these rows).

## Least-sure state-respondent filings (ML department, lowest confidence first)

| filing | dept | dept_conf | why |
|---|---|---|---|

## State-respondent filings with NO department (require human routing)

| filing | why |
|---|---|

## Filings flagged for review although predicted NOT state

| filing | p(state) | why |
|---|---|---|
| (none - no prediction fell inside the review band) | | |

## Predicted NOT state, but closest to the decision boundary

Review band: predicted N with p(state) >= 0.30 is flagged for human review. These are the
highest p(state) among the predicted-N filings - the first places a future
state filing pattern unknown to the rules and the model would surface.

| filing | p(state) | respondents |
|---|---|---|
| EF300403 | 0.07 | R-1 Union of India, rep. by its Secretary, Ministry of Home Affairs, New Delhi; R-2 The Re |
| EF300166 | 0.07 | R-1 Union of India, rep. by its Secretary, Ministry of Home Affairs, New Delhi; R-2 The Re |
| EF301324 | 0.07 | R-1 Union of India, rep. by its Secretary, Ministry of Home Affairs, New Delhi; R-2 The Re |
| EF302231 | 0.06 | R-1 Union of India, rep. by its Secretary, Ministry of Home Affairs, New Delhi; R-2 The Re |
| EF301106 | 0.06 | R-1 M/s. Sivakasi Textiles Pvt. Ltd., rep. by its Managing Director; R-2 The Presiding Off |
| EF300531 | 0.06 | R-1 M/s. Kumbakonam Textiles Pvt. Ltd., rep. by its Managing Director; R-2 The Presiding O |
| EF300795 | 0.06 | R-1 Union of India, rep. by its Secretary, Ministry of Home Affairs, New Delhi; R-2 The Re |
| EF300331 | 0.06 | R-1 Union of India, rep. by its Secretary, Ministry of Home Affairs, New Delhi; R-2 The Re |
| EF300380 | 0.06 | R-1 M/s. Kumbakonam Textiles Pvt. Ltd., rep. by its Managing Director; R-2 The Presiding O |
| EF300132 | 0.06 | R-1 M/s. Pollachi Textiles Pvt. Ltd., rep. by its Managing Director; R-2 The Presiding Off |
