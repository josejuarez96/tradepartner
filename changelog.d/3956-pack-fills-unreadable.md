- The pack says so when the fills record cannot be read, instead of reading the book as flat
### Fixed
- picks pack: a fills record that exists but cannot be parsed prints `fills record unreadable: holdings unknown` under the holdings heading and lists no name as not yet filled; a missing record behaves as before (#3956).
