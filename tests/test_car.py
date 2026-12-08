"""CAR parsing, using the text/tables pdfplumber extracts from the real CS212 S26 CAR."""

from grade_review.car import parse_car_content
from grade_review.terms import parse_term

TEXT = """COURSE ASSESSMENT REPORT ON CS212
Introduction to Programming for Analysts
Spring 2026
TEXT: Programming in Python 3 with zyLabs, Bailey Miller, zyBooks, ISBN 13: 979-8-203-04984-1
COURSE DIRECTOR: Capt Dylan Hyder
OTHER INSTRUCTORS: Capt Tiffany Phan
CURRICULUM COMMITTEE REVIEWER: Dr. Steve Fulton
1. TOPICS COVERED:
3. GRADING BASIS:
4. FINAL COURSE GRADE DISTRIBUTION:
Number of
34
Students
Course
87.54%
Mean
Avg GPA 3.28
Standard
5.4%
Deviation
Average GPA for last five offerings of course:
SEMESTER/YEAR Average GPA
Spring 2025 3.257
Spring 2024 3.236
Spring 2023 3.26
Spring 2022 3.07
Spring 2021 3.2
"""

TABLES = [
    [["Prep", "GRs (4)", "Quizzes", "PEXs (3)", "Final\nProject"], ["9%", "40%", "6%", "23%", "22%"]],
    [
        ["Number of\nStudents", "34"] + [None] * 9,
        ["Course\nMean", "87.54%"] + [None] * 9,
        ["Avg GPA", "3.28"] + [None] * 9,
        ["Standard\nDeviation", "5.4%"] + [None] * 9,
        ["Number of\nSections", "2"] + [None] * 9,
        ["Grades", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D", "F"],
        ["Number\nEarning", "9", "4", "3", "15", "1", "1", "0", "0", "1", "0"],
    ],
    [["SEMESTER/YEAR", "Average GPA"], ["Spring 2025", "3.257"], ["Spring 2024", "3.236"],
     ["Spring 2023", "3.26"], ["Spring 2022", "3.07"], ["Spring 2021", "3.2"]],
]


def test_parse_real_car_layout():
    car = parse_car_content(TEXT, TABLES)
    assert car.course_code == "CS212"
    assert car.course_title == "Introduction to Programming for Analysts"
    assert car.term == parse_term("Spring 2026")
    assert car.course_director == "Capt Dylan Hyder"
    assert car.other_instructors == "Capt Tiffany Phan"
    assert (car.students, car.mean, car.avg_gpa, car.std, car.sections) == (34, 87.54, 3.28, 5.4, 2)
    assert car.distribution == {"A": 9, "A-": 4, "B+": 3, "B": 15, "B-": 1, "C+": 1, "C": 0, "C-": 0, "D": 1, "F": 0}
    assert car.warnings == []
    points = [(p.term.short, p.gpa) for p in car.all_gpa_points()]
    assert points == [("S21", 3.2), ("S22", 3.07), ("S23", 3.26), ("S24", 3.236), ("S25", 3.257), ("S26", 3.28)]


def test_text_fallback_without_tables():
    car = parse_car_content(TEXT, [])
    assert car.avg_gpa == 3.28
    assert car.students == 34
    assert len(car.history) == 5


def test_non_car_pdf_warns():
    car = parse_car_content("Some unrelated document", [])
    assert any("header" in w for w in car.warnings)
    assert any("five offerings" in w for w in car.warnings)


def test_distribution_from_text_when_table_is_one_merged_cell():
    # The real CS110 S26 CAR: pdfplumber merges section 4 into one cell, so only the text has it.
    text = TEXT.replace("Average GPA for last five", """Number of
24
Sections
Grades A A- B+ B B- C+ C C- D F
Number
127 23 27 79 19 17 61 12 26 7
Earning
Average GPA for last five""")
    car = parse_car_content(text, [])
    assert car.distribution == {"A": 127, "A-": 23, "B+": 27, "B": 79, "B-": 19,
                                "C+": 17, "C": 61, "C-": 12, "D": 26, "F": 7}
    assert not any("distribution" in w for w in car.warnings)
    assert any("distribution" in w for w in parse_car_content(TEXT, []).warnings)
