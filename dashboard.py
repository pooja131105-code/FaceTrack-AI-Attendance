
import sqlite3
from pathlib import Path

import pandas as pd
import streamlit as st

# FaceTrack database
DB_PATH = Path(__file__).resolve().parent / "facetrack.db"

st.set_page_config(
    page_title="FaceTrack Dashboard",
    page_icon="📸",
    layout="wide"
)

st.title("FaceTrack Attendance Dashboard")
st.caption("AI-Based Student Attendance System")

if st.button("🔄 Refresh Attendance"):
    st.rerun()

if not DB_PATH.exists():
    st.error("Attendance database not found. Please check facetrack.db.")
    st.stop()

try:
    with sqlite3.connect(
        f"file:{DB_PATH.as_posix()}?mode=ro",
        uri=True
    ) as connection:
        df = pd.read_sql_query(
            """
            SELECT
                student_name AS 'Student Name',
                attendance_date AS 'Date',
                attendance_time AS 'Time',
                session_name AS 'Session'
            FROM attendance
            ORDER BY attendance_date DESC, attendance_time DESC
            """,
            connection
        )
except Exception as error:
    st.error(f"Could not read attendance records: {error}")
    st.stop()

if df.empty:
    st.info("No attendance records found yet.")
    st.stop()

total_records = len(df)
total_students = df["Student Name"].nunique()
latest_date = df["Date"].max()

col1, col2, col3 = st.columns(3)

col1.metric("Total Attendance Records", total_records)
col2.metric("Students Recorded", total_students)
col3.metric("Latest Attendance Date", latest_date)

st.subheader("Attendance Records")

search_name = st.text_input("Search by student name")
sessions = ["All"] + sorted(df["Session"].dropna().unique().tolist())
selected_session = st.selectbox("Filter by session", sessions)

filtered_df = df.copy()

if search_name.strip():
    filtered_df = filtered_df[
        filtered_df["Student Name"].str.contains(
            search_name, case=False, na=False
        )
    ]

if selected_session != "All":
    filtered_df = filtered_df[
        filtered_df["Session"] == selected_session
    ]

st.dataframe(filtered_df, use_container_width=True, hide_index=True)

st.caption(
    "This dashboard displays saved attendance records only. "
    "Absent status is not calculated from the current database."
)
