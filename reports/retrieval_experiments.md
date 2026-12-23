# Retrieval experiment comparison (reranker not used)

- Data: `golden_data.jsonl` - 187 rows evaluated (150 answerable, 37 unanswerable)
- Deltas are against the baseline row (percentage points; MRR and scores absolute). **Bold** = best in column.
- For ACL leak and no-evidence pass-through, lower is better. Check them before accepting a recall gain.

| Config | k | min_rel | fetch | Recall@k | Hit rate | Precision@k | Ctx precision | MRR | Follow-up recall | ACL leak | No-evid. pass | Top-1 (ans.) | Top-1 (unans.) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 5 | 0.25 | 10 | 67.4% | 74.0% | 18.1% | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| k=3 | 3 | 0.25 | 10 | 64.6% (-2.8) | 70.7% (-3.3) | 28.2% (+10.1) | 64.6% (-0.6) | 0.649 (-0.008) | 73.7% (-5.3) | **0.0%** | 70.3% | 0.571 | 0.458 |
| k=8 | 8 | 0.25 | 10 | 70.1% (+2.7) | **76.0% (+2.0)** | 12.1% (-6.0) | 64.8% (-0.4) | 0.660 (+0.003) | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| k=10 | 10 | 0.25 | 10 | **71.1% (+3.7)** | **76.0% (+2.0)** | 9.9% (-8.3) | 64.3% (-1.0) | 0.660 (+0.003) | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| min_relevance=None | 5 | off | 10 | 67.4% | 74.0% | 18.1% | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| min_relevance=0.2 | 5 | 0.2 | 10 | 67.4% | 74.0% | 18.1% | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| min_relevance=0.3 | 5 | 0.3 | 10 | 67.4% | 74.0% | 18.4% (+0.3) | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| min_relevance=0.4 | 5 | 0.4 | 10 | 66.5% (-0.9) | 73.3% (-0.7) | 22.0% (+3.9) | 65.0% (-0.2) | 0.654 (-0.003) | 79.0% | **0.0%** | **62.2% (-8.1)** | 0.571 | 0.458 |
| fetch=5 | 5 | 0.25 | 5 | 67.4% | 74.0% | 18.1% | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| fetch=20 | 5 | 0.25 | 20 | 67.4% | 74.0% | 18.1% | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| fetch=30 | 5 | 0.25 | 30 | 67.4% | 74.0% | 18.1% | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| query_strategy=question_only | 5 | 0.25 | 10 | 64.7% (-2.7) | 71.3% (-2.7) | 17.6% (-0.5) | 61.0% (-4.2) | 0.615 (-0.042) | 57.9% (-21.1) | **0.0%** | 70.3% | 0.559 (-0.011) | 0.458 |
| query_strategy=last_user_plain | 5 | 0.25 | 10 | 67.4% | 74.0% | 18.1% | 65.5% (+0.3) | 0.660 (+0.003) | 79.0% | **0.0%** | 70.3% | 0.569 (-0.002) | 0.458 |
| query_strategy=last2_user_followup | 5 | 0.25 | 10 | 67.4% | 74.0% | 18.1% | 65.2% | 0.657 | 79.0% | **0.0%** | 70.3% | 0.571 | 0.458 |
| query_strategy=last_user_answer | 5 | 0.25 | 10 | 68.0% (+0.7) | 74.7% (+0.7) | 18.3% (+0.1) | **65.6% (+0.4)** | **0.661 (+0.004)** | **84.2% (+5.3)** | **0.0%** | 70.3% | 0.586 (+0.015) | 0.458 |
| clean_query=True | 5 | 0.25 | 10 | 67.2% (-0.2) | 73.3% (-0.7) | 18.0% (-0.1) | 63.2% (-2.1) | 0.641 (-0.016) | 79.0% | 8.3% (+8.3) | 70.3% | 0.557 (-0.014) | 0.450 (-0.008) |
| per_doc_cap=1 | 5 | 0.25 | 10 | 54.4% (-13.0) | 61.3% (-12.7) | **40.7% (+22.5)** | 60.3% (-4.9) | 0.603 (-0.054) | 63.2% (-15.8) | **0.0%** | 70.3% | 0.571 | 0.458 |
| per_doc_cap=2 | 5 | 0.25 | 10 | 64.0% (-3.4) | 70.7% (-3.3) | 27.2% (+9.1) | 64.7% (-0.6) | 0.649 (-0.008) | 73.7% (-5.3) | **0.0%** | 70.3% | 0.571 | 0.458 |
| per_doc_cap=3 | 5 | 0.25 | 10 | 65.8% (-1.6) | 72.0% (-2.0) | 21.5% (+3.4) | 64.7% (-0.5) | 0.652 (-0.005) | 73.7% (-5.3) | **0.0%** | 70.3% | 0.571 | 0.458 |
| mmr_lambda=0.5 | 5 | 0.25 | 10 | 60.2% (-7.2) | 68.0% (-6.0) | 15.3% (-2.8) | 53.9% (-11.3) | 0.550 (-0.107) | 73.7% (-5.3) | **0.0%** | 70.3% | 0.558 (-0.013) | 0.449 (-0.009) |
| mmr_lambda=0.7 | 5 | 0.25 | 10 | 63.4% (-4.0) | 71.3% (-2.7) | 16.4% (-1.7) | 55.8% (-9.5) | 0.563 (-0.094) | 79.0% | **0.0%** | 70.3% | 0.558 (-0.013) | 0.449 (-0.009) |
| mmr_lambda=0.9 | 5 | 0.25 | 10 | 63.8% (-3.6) | 71.3% (-2.7) | 16.8% (-1.3) | 57.2% (-8.1) | 0.574 (-0.083) | 79.0% | **0.0%** | 70.3% | 0.558 (-0.013) | 0.449 (-0.009) |

## Config details

| Config | query_strategy | clean_query | per_doc_cap | mmr_lambda | errors |
|---|---|---|---|---|---|
| baseline | last_user_followup | False | None | None | 0 |
| k=3 | last_user_followup | False | None | None | 0 |
| k=8 | last_user_followup | False | None | None | 0 |
| k=10 | last_user_followup | False | None | None | 0 |
| min_relevance=None | last_user_followup | False | None | None | 0 |
| min_relevance=0.2 | last_user_followup | False | None | None | 0 |
| min_relevance=0.3 | last_user_followup | False | None | None | 0 |
| min_relevance=0.4 | last_user_followup | False | None | None | 0 |
| fetch=5 | last_user_followup | False | None | None | 0 |
| fetch=20 | last_user_followup | False | None | None | 0 |
| fetch=30 | last_user_followup | False | None | None | 0 |
| query_strategy=question_only | question_only | False | None | None | 0 |
| query_strategy=last_user_plain | last_user_plain | False | None | None | 0 |
| query_strategy=last2_user_followup | last2_user_followup | False | None | None | 0 |
| query_strategy=last_user_answer | last_user_answer | False | None | None | 0 |
| clean_query=True | last_user_followup | True | None | None | 0 |
| per_doc_cap=1 | last_user_followup | False | 1 | None | 0 |
| per_doc_cap=2 | last_user_followup | False | 2 | None | 0 |
| per_doc_cap=3 | last_user_followup | False | 3 | None | 0 |
| mmr_lambda=0.5 | last_user_followup | False | None | 0.5 | 0 |
| mmr_lambda=0.7 | last_user_followup | False | None | 0.7 | 0 |
| mmr_lambda=0.9 | last_user_followup | False | None | 0.9 | 0 |
