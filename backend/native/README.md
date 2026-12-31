# Historical C++17 matcher — optional offline reference

Build with `python backend/native/build.py`. Run its real-native tests with
`python -m unittest discover -s backend/native -v`.

The deployed application uses `backend/app/matching.py` and RapidFuzz.
It neither loads this library nor needs a compiler. Only the offline test
uses `reference.py` and ctypes to compare the new matcher against the old
implementation and exercise the old UTF-8 and input bounds. Tests here skip
without the binary; the frozen examples in `backend/tests/test_search_parity.py`
always run.

Python performs Unicode NFKC/casefold, a small documented bilingual alias set,
unit canonicalization, and conservative spec-preserving normalization. The C++
kernel operates on Unicode codepoints (not UTF-8 byte edit distance).

Its asymmetric query-to-description relevance combines 70% greedy query-token
coverage, 20% character trigram Dice similarity, and 10% optimal string alignment
edit similarity. Token similarity is 65% edit similarity and 35% trigram Dice.
Exact token subsets have a 0.94 floor. Tokens containing digits require exact
matching; a missing numeric token caps relevance at 0.55. This does not replace
explicit material/size compatibility validation by the ranking layer.

The resulting value is lexical relevance, **not vendor availability probability**.
The kernel does not infer stock, prices, delivery dates, or vendor reliability.
