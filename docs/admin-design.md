# Admin design system

The admin console uses the Overview layout selected from the dashboard prototypes. Sign-in, user management and the overview extend `admin/base.html`. Their shared styles live in `api/static/admin/design.css`. Chart and directory layout rules live in `overview.css`.

| Element | Use |
| --- | --- |
| Canvas and panels | Use the paper background with warm white panels. Shared border, radius, padding and gap tokens keep the overview and forms aligned. |
| Typography | Use the locally hosted DM Sans for headings and controls. Use monospace for chart scales, timestamps and keys. |
| Accent | Use terracotta for the total traffic card and sign-in header. Download and upload use separate, labeled colors. |
| Status | Pair each colored dot with a text label. Show both conditions on a user who is disabled and expired. Count that user once under Disabled in the access breakdown. |
| Actions | Use one dark primary action per form. Keep **Copy import link** beside the username so copying leaves the row open or closed as it was. Place account changes inside the expanded user record. Confirm resets and deletion. |
| Small screens | Stack panels, keep labels beside each user's values and allow the chart to scroll within its panel. Keep controls reachable by keyboard and show focus on interactive elements. |
