- #3914: statement facts derive point-in-time discrete quarters (Q2-Q4 from year-to-date figures), TTM from four abutting quarters (else null with a reason); the pack and the frame's quarter growth use them.
### Added
- store.statement_derivation: point-in-time discrete quarters, TTM, annual and instant figures from statement_facts; explore's quarter fundamental_yoy and the frame's quarter growth features use derived quarters, so Q2-Q4 no longer go missing for year-to-date filers (#3914).
### Changed
- Pick pack: statement figures are printed like for like as <fact>_quarter, _ttm, _annual (flows) and _instant (balance sheet), each with period end, period days, known_at and a reason when blank, instead of the latest figure of any length (#3914).
