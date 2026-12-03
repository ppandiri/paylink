# Paylink design system

Paylink uses the precision of a financial statement and the pace of an editorial spread. The hero pairs a left-aligned message with a single original engraving that follows an invoice through verification and accounting sync. The layout moves between editorial spreads, ruled rows and a working cost comparison.

## Research and decisions

| Rendered reference | Applied principle |
| --- | --- |
| [Mercury](https://mercury.com/) | A quiet navigation and singular atmospheric image set the pace. Paylink uses a forest engraving and an asymmetric composition with its own wordmark and content. |
| [Adyen](https://www.adyen.com/) | The filmed checkout locates the service in a real business operation. Paylink uses invoice, verification and sync as legible points in the engraving and actual checkout flow. |
| [Modern Treasury](https://www.moderntreasury.com/) | White space and a faint grid make technical material feel deliberate. Paylink uses a lightly ruled grid within its engraving and compact tabular administration. |
| [WorkOS](https://workos.com/) | Left-aligned text and a separate technical illustration clarify complex operations. Paylink uses a restrained reading order and puts setup tasks in one narrow column. |
| [Stripe](https://stripe.com/) | Distinct pagination and section treatments progressively move from proposition to concrete product. Paylink alternates illustration, cost comparison and operational description. |

The rendered [Siteinspire](https://www.siteinspire.com/) catalogue and [Awwwards](https://www.awwwards.com/) collection showed how a single visual can anchor a page. [Typewolf](https://www.typewolf.com/) and [Fonts In Use](https://fontsinuse.com/) informed the contrast between display and interface typography. [Are.na](https://www.are.na/) contributed space around textual groups and [Mobbin](https://mobbin.com/) informed navigation scale and short task labels. The Paylink checkout prioritizes the verified merchant, invoice and total before forwarding the buyer to Finix.

## Tokens and layout

- Manrope is the display and wordmark typeface. Inter is the body, form and table typeface. Local variable font files include their licenses. Monetary values use tabular figures.
- Warm paper #FAFAF7, secondary surface #F0F2EF, ink #14251F, muted ink #596761, accent #17694A, dark forest #102D23, border #DCE2DD, and white #FFFFFF. State colors use success #16734A, error #B42318 and warning #946200.
- The responsive marketing grid spans twelve desktop columns with 1240 px maximum measure. Spacing uses multiples of four or eight where practical. Buttons and inputs use a 7 px radius.
- Use links for navigation, buttons for mutations, visible keyboard focus, labeled fields, status text and semantic data tables. Account and checkout content use narrower measures. Motion is limited to interaction and respects reduced-motion preferences.

## Browser verification

Playwright with Chrome rendered the reference homepages and Paylink. Screenshots covered landing at 375, 768, 1024 and 1440 px, calculator, registration, onboarding, checkout, demo confirmation, internal operations and empty/error states. Axe checks used the WCAG 2.2 AA rule set and applicable prior-level rules. Visual iteration refined the hero line break, mobile illustration captions and operator search alignment. Provider-hosted pages require approved sandbox credentials for end-to-end visual verification.
