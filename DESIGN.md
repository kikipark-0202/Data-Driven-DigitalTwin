---
version: alpha
name: Groww
description: "Start Online Investing in Stocks & Direct Mutual Funds with India's No. 1 Stock Broker - Groww.
    Equity Trading, F&O, Direct Mutual Funds with Zero-commission & 24x7 support."
sourceUrl: "https://groww.in/"

colors:
  text: "#44475b"
  accent: "#04b488"
  border: "#f0f0f2"
  primary: "#44475b"
  surface: "#060809"
  background: "#ffffff"
  on-primary: "#ffffff"
  text-muted: "#7c7e8c"

typography:
  display:
    fontFamily: "Soehne"
    fontSize: 88px
    fontWeight: 535
    lineHeight: 1.1
  heading:
    fontFamily: "Soehne"
    fontSize: 48px
    fontWeight: 500
    lineHeight: 1.5
  body:
    fontFamily: "GrowwSans, NotoSans, system-ui"
    fontSize: 16px
    fontWeight: 435
    lineHeight: 1.5

spacing:
  base: 4px
  scale: [4, 8, 12, 16, 20, 24, 32, 40]

radius:
  lg: 22px
  md: 12px
  sm: 8px
  xl: 24px

motion:
  duration-fast: 50ms
  duration-base: 400ms
  duration-slow: 1500ms
  easing: "ease-out"

breakpoints: [601px, 768px, 800px, 1800px]
---

## Rationale

Groww’s measured palette pairs a white page with dark, restrained text and a distinctive green accent. This creates a clear, calm foundation for financial tasks, where people need to scan choices, figures, and explanations without competing visual noise.

The typography supports both quick reading and strong page hierarchy. A generous display style can make major investing themes easy to recognize, while the body style keeps product details, prices, and form labels readable.

The harvested page topics span stocks, mutual funds, SIPs, and trading tools. Build screens around clear sections and direct next steps, using a consistent set of controls so people can move between different financial tasks without learning a new visual language.

## 1. Visual Theme & Atmosphere

Treat the page as a light, open workspace. Use white for the main canvas, dark text for important information, and the green accent sparingly for non-text signals. The overall impression should be composed and practical, not decorative or urgent.

Give each topic a clear place in the page hierarchy. A screen about SIP investing, trading, or a calculator should lead with a concise section title, followed by a short explanation and the relevant control or information panel. Keep related content together and avoid presenting every available feature with equal visual weight.

Use dark areas cautiously. The measured dark surface color can frame non-text visual content, but do not place text on it: the measured text-on-surface contrast is only 2.2:1. Recommendation: keep text and interactive controls on white panels, and reserve the dark surface for non-text framing only.

## 2. Color System

- Page background: `#ffffff`. Use as the main canvas and the fill for light controls and panels.
- Text and primary action: `#44475b`. Use for primary text and as the fill of primary buttons. Text on the white page background measures 9.14:1.
- On-primary text: `#ffffff`. Use for text on primary buttons. White on the primary color measures 9.14:1.
- Surface: `#060809`. Use only as a dark, non-text framing color. Do not put the measured text color on this surface; that pair measures 2.2:1 and fails WCAG AA.
- Border: `#f0f0f2`. Use for subtle separation between regions, not as the sole outline of an interactive component.
- Accent: `#04b488`. Use for non-text selected-state indicators and small visual highlights. Do not use it as text on white, because no contrast ratio for that pair was measured.
- Muted text: `#7c7e8c`. Its measured contrast on white is 4.02:1, below WCAG AA for normal text. Do not use it for essential body copy, form labels, or other normal-sized text.

Use the dark primary color for readable text on white, and white text on the primary button fill. This follows the measured contrast pairs and keeps the key choices legible. Recommendation: use a 2px green bottom border to identify a selected navigation item, while keeping its label in the primary text color.

## 3. Typography

Use GrowwSans, NotoSans, or system-ui for body copy and controls. The measured body style is 16px, weight 435, with a 1.5 line height. Keep this style for labels, explanatory copy, prices, and button text so the main interface reads consistently.

Use Soehne for display and heading text. The display style is 88px at weight 535 with a 1.1 line height; reserve it for a single prominent page statement. The heading style is 48px at weight 500 with a 1.5 line height; use it for major page or section headings, not repeated card titles.

Recommendation: keep supporting copy at the measured 16px body size and use the measured heading style to separate major sections. Do not use muted text for essential copy, since its measured contrast on white falls below the normal-text AA threshold. Keep each heading close to the content it introduces.

## 4. Components & Patterns

Use consistent controls across the screen. The following component specifications are recommendations based on the measured palette, radii, spacing, and type styles.

- **Primary button:** Recommendation: fill `#44475b`, text `#ffffff`, and border `#44475b` at 1px. Use a 12px radius, padding of 12px 16px, and 16px type at weight 435. The white-on-primary text pair measures 9.14:1.
- **Secondary button:** Recommendation: fill `#ffffff`, text `#44475b`, and border `#44475b` at 1px. Use a 12px radius, padding of 12px 16px, and 16px type at weight 435. The primary text on white measures 9.14:1.
- **Card or panel:** Recommendation: fill `#ffffff`, text `#44475b`, and border `#44475b` at 1px. Use a 22px radius, 24px padding, and 16px type at weight 435. Keep each card focused on one related task or group of information.
- **Input:** Recommendation: fill `#ffffff`, text `#44475b`, and border `#44475b` at 1px. Use an 8px radius, padding of 12px 16px, and 16px type at weight 435. Keep its label visible above the field rather than relying on placeholder text.
- **Navigation:** Recommendation: fill `#ffffff`, text `#44475b`, and border `#44475b` as a 1px bottom border. Use a 12px radius, 16px padding, and 16px type at weight 435. Mark the current item with a 2px `#04b488` bottom border, not a text color change.
- **Section header:** Recommendation: fill `#ffffff`, text `#44475b`, and border `#44475b` as a 1px bottom border. Use an 8px radius, 16px padding, and 48px type at weight 500. Place the related explanation or content directly below it.

Use a primary button for the main action in a section and a secondary button when an equally important alternative is needed. Give inputs and buttons short, explicit labels that describe their task. Do not use the pale measured border color as the only edge around a control, because it is too subtle to define an interactive boundary clearly.

## 5. Spacing & Layout

The measured spacing base is 4px, with a scale of 4, 8, 12, 16, 20, 24, 32, and 40px. Use values from this scale for component padding, gaps, and section spacing. Recommendation: use 16px between a label and its control, 24px inside a card, and 40px between major sections.

Measured breakpoints are 601px, 768px, 800px, and 1800px. Treat them as responsive layout boundaries rather than fixed device categories. Recommendation: switch from a single-column layout to a wider arrangement at 768px, and keep reading and control order intact at every boundary.

At narrow widths, let cards and inputs use the available content width and keep buttons easy to reach. At wider widths, group related panels without stretching text across the entire screen. Use whitespace to distinguish tasks instead of adding extra borders to every content group.

## 6. Motion & Interaction

The measured motion durations are 50ms for fast transitions, 400ms for base transitions, and 1500ms for slow transitions. The measured easing is `ease-out`. Recommendation: use 50ms for immediate control feedback, such as a pressed state; use 400ms for a panel or menu transition; reserve 1500ms for nonessential, slow visual movement.

Keep motion informative and brief. A selected navigation state should be identifiable by its indicator without animation, and users should not need to wait for a transition to read content or use a control.

Use the same visual feedback for equivalent controls throughout a screen. Provide clear pressed and selected states, and do not rely on motion alone to communicate a state change.

## Accessibility

Build around clear labels, legible text, and controls with visible boundaries. Keep important content in the high-contrast primary text color on white. Do not use the measured muted color for normal-sized essential text, and do not pair the measured text color with the dark surface.

### Contrast Ratios

- Text `#44475b` on background `#ffffff`: 9.14:1, passes WCAG AA for normal text at 4.5:1.
- Muted text `#7c7e8c` on background `#ffffff`: 4.02:1, fails WCAG AA for normal text at 4.5:1.
- On-primary text `#ffffff` on primary `#44475b`: 9.14:1, passes WCAG AA for normal text at 4.5:1.
- Primary `#44475b` on background `#ffffff`: 9.14:1, passes WCAG AA for normal text at 4.5:1.
- Text `#44475b` on surface `#060809`: 2.2:1, fails WCAG AA for normal text at 4.5:1.

### Minimum Requirements

- Touch target: 44x44px minimum
- Focus indicator: 2px outline, 2px offset

---

AI-written from measured design tokens, page text and signals. Model: openai/gpt-6-luna. Date: 2026-10-05. Review status: unreviewed.
