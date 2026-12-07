Remove the AI-generated slop the diff introduced:
- Extra comments that a human wouldn't add or are inconsistent with the rest of the file. Prefer no comments at all.
- Extra defensive checks or try/catch blocks that are abnormal for that area of the codebase (especially if called by trusted / validated codepaths).
- Casts to any to get around type issues.
- Any other style that is inconsistent with the file.

Report at the end with only a 1-3 sentence summary of what you changed.
