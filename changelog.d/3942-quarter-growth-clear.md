- Explore quarter growth now clears when a later fact empties a security's only valid quarter pair; the pick pack asks for book_equity, not total_equity (#3942).
### Fixed
- explore: quarter growth is null from the moment a later-known fact leaves a security no valid quarter pair, instead of keeping the old figure until max_age_days (#3942).
- picks pack: the equity column reads the store's book_equity fact (it asked for total_equity and was always blank) (#3942).
