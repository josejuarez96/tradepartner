- Form 4 amendments are identified by form type (4/A) in the desk pack and explore, not dateOfOriginalSubmission, so a 4/A with a missing original date no longer double-counts (#4107).
### Fixed
- Every Form 4 reader (desk pack insider flow, explore frame and conditions) separates originals from amendments by the filing's form type through one shared predicate, so a 4/A with no dateOfOriginalSubmission is no longer counted as an original trade (#4107).
