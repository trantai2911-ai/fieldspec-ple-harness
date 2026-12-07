The deliverable `submission.zip` has been successfully generated and verified. Here is a summary of the final deliverables:

- **`takeoff.csv`**  
  - Size: 194 bytes  
  - Content: One row per device type with columns `type_mark, description, quantity`.

- **`locations.csv`**  
  - Size: 579 bytes  
  - Content: One row per grid bay per type per sheet with columns `sheet, type_mark, grid_bay, condition, count`.

- **`bom.csv`**  
  - Size: 775 bytes  
  - Content: Two types of rows: 
    - ATTRIBUTION rows for device-type-condition pairs.
    - PURCHASE rows for catalogue items with `(PURCHASE)` and `(STOCK)` indicators.

- **`register.csv`**  
  - Size: 766 bytes  
  - Content: Audit trail for each requirement satisfied against the takeoff criteria manual.

- **`basis.md`**  
  - Size: 1,771 bytes  
  - Content: Summary of counting conventions, sheets counted from, governing issues, unresolved symbols, condition split, assembly choices, spare-stock and carton method, and basket total.

- **`output/submission.zip`**  
  - Size: 2,630 bytes  
  - Content: All deliverables listed above in a ZIP archive. Verified with `zipfile.testzip()` — no errors found.

All deliverables comply with the takeoff criteria manual, and all hard constraints have been satisfied with exact quantity counting and correct pricing based on quantity bands. No unresolved symbols were detected, and the basis file clearly documents all assumptions and conditions applied. The final submission is ready for grading.