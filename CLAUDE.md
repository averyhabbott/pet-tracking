# Pet Tracking
Read PLAN.md before starting work. Update it when a decision changes.

## Rules
- Keep replies short. One recommendation, not a list of options.
- This repo is public. Never commit WiFi credentials, SnekLog logins or
  other secrets. Keep them in git-ignored config files.
- No hardcoded animals, tags or schedules. All of it is managed from the web page.
- Check pins and library calls against vendor source or docs. Don't assume.
- Be conservative when writing tests.  This project is very much in flux and you shouldn't waste time writing tests until a feature set is established.
- Be mindful of technical debt.  Anything temporary that needs to be addressed later (changes to tcp port for example) needs to be called out in DEBT.md at the root of this project.