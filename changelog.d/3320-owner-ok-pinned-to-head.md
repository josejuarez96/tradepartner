- The owner's word on a class-B PR names a head: owner-ok needs an owner-ok comment with the approved SHA, and a later class-B change voids it ([#3320](https://github.com/josejuarez96/tradepartner/issues/3320))
### Fixed
- `merge_train.py` took the `owner-ok` label alone, so pushes after the owner's word rode on it; the approval comment now names a head, and a class-B path changed since that head makes the PR ineligible, while a main merge or a class-A-only change does not (#3320)
