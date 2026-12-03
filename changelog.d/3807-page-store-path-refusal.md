- Dashboard book_actions and lab_child refuse an unknown ~user in a page store path instead of raising.
### Fixed
- Book and Lab actions refuse an unknown `~user` in the page's store path instead of raising `RuntimeError` (#3807).
