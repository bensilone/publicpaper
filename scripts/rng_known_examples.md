# Known seeded-generator examples

Papers named by the two public write-ups from December 2026, with the
location each write-up gives. Nothing here is a finding of this project.
Identifiers are copied from those pages. A DOI is listed only when the page
prints it or links it.

Sources:

- Blacklight, “Hundreds of papers report randomly generated numbers as data”
  (10 Dec 2026), https://blacklight.science/posts/papers-report-rng-data/
- Dan Elton, “Detecting unreported random number generator usage in scientific
  papers and datasets” (10 Dec 2026),
  https://moreisdifferent.blog/p/detecting-random-number-generator

## Blacklight

| DOI | Where the values are | What the page says |
| --- | --- | --- |
| 10.1371/journal.pone.0344573 | Figure 1, oxygen uptake (VO2) for 15 athletes in a 3000 m time trial. Deposited values: Zenodo 17702665 (DOI 10.5281/zenodo.17702665). | `VO2 = 3.58 + 0.25 * np.random.randn(15)` after `np.random.seed(42)`, to 14 decimal places. |
| 10.1038/s41586-021-03200-3 | Fig. 2h, 78 direction angles. Source data: `41586_2021_3200_MOESM19_ESM.xlsx` linked from the page. | Default MATLAB random normal: `z = randn(1236, 1); angles = round(30 * z(1159:end), 4)`. Hoijman et al., Nature 590, 618–623 (2021). |

The Blacklight page also embeds a long list of other DOIs. Those rows do not
state, in the article text, which column or figure the values came from, so
they are not repeated here.

## Dan Elton

| DOI | Where the values are | What the page says |
| --- | --- | --- |
| 10.1155/ijta/8828363 | Named as an illustrative figure finding. The page does not state the seed, the generator, or which series. | Swetha K, Kiran, KVD. International Journal of Telemedicine and Applications 2025:8828363. |
| 10.1002/acn3.51800 | Figures 5, 6, and 7, day-7 and day-14 edema volumes. | R’s generator with seed 1. Xiangyu Zhu et al., Annals of Clinical and Translational Neurology 10(7), 1186–1199, 2023. |
| 10.3389/fnume.2026.1784215 | Table 1 (“Characteristics of included studies.”), columns Year, Country/Region, Sample Size(TARE), Mean Age(years), and about half of Male(%). 40 rows. | NumPy legacy generator after `np.random.seed(42)`. Hongyin Lin, Quanhui Tan. Frontiers in Nuclear Medicine 6, 1784215, 2026. |
| 10.1038/s41467-022-35074-y | Figure 4 supplementary file, the three “IGL” curves. | Default MATLAB Mersenne Twister, seed 5489 internally (`0` in code). Ernesto De la Paz et al., Nature Communications 13, 7405, 2022. |
| 10.1126/sciadv.adx5951 | Supplementary file for Figures 1I, 5B, S1, S6, S12, and S22. Figure 1I, “elicited mature leaf” panel: 216 points. Figure 5B larval masses at 25 and 50 mM sucrose, and the glucose and fructose columns at 25 and 50 mM in Figure S12, are described as adjacent in the same stream. | R `set.seed(1234)` for the 216 points in Figure 1I. Zhiyao Mao et al., Science Advances 11(44), eadx5951, 2025. |
| 10.3389/fnut.2026.1795528 | Figure 2B, PCoA coordinates, four sets of points. Figure 4A and 4B, 55 dots per panel. Zenodo dataset DOI 10.5281/zenodo.18846564. The page says the last sheet of that spreadsheet states the dataset is synthetic practice data. | Figure 2B: MATLAB `randn` with seed 123. Figure 4: MATLAB `randn` with seed 456. Cheng Lu, Chuan Liu, Gang Qin, and Guangqing Song. Frontiers in Nutrition 13, 1795528, 2026. |

The page also links 10.1371/journal.pone.0263023. That link is a survey citation
in the discussion, not one of the generator examples.
