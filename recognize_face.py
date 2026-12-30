
from attendance_db import create_database, mark_attendance
import cv2
import os
import time
from collections import defaultdict, deque

create_database()

SESSION_NAME = "Session 1"
CONFIDENCE_THRESHOLD = 60
REQUIRED_MATCHES = 5

marked_this_run = set()
recent_predictions = defaultdict(
    lambda: deque(maxlen=REQUIRED_MATCHES)
)

model_file = "trainer/face_model.yml"
labels_file = "trainer/labels.txt"

if not os.path.exists(model_file) or not os.path.exists(labels_file):
    print("Model files not found. Please train the model first.")
    raise SystemExit

recognizer = cv2.face.LBPHFaceRecognizer_create()
recognizer.read(model_file)

labels = {}
with open(labels_file, "r", encoding="utf-8") as file:
    for line in file:
        label, name = line.strip().split(",", 1)
        labels[int(label)] = name

face_cascade = cv2.CascadeClassifier(
    cv2.data.haarcascades
    + "haarcascade_frontalface_default.xml"
)

camera = cv2.VideoCapture(0, cv2.CAP_DSHOW)

if not camera.isOpened():
    print("Unable to open camera.")
    raise SystemExit

camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)

window_name = "FaceTrack - Recognition"
cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
cv2.resizeWindow(window_name, 800, 600)

last_detection = 0
results = []

print("FaceTrack test started. Press Q to exit.")
print("Attendance requires 5 consecutive matching detections.")

try:
    while True:
        ret, frame = camera.read()

        if not ret:
            print("Unable to read camera frame.")
            break

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        small_gray = cv2.resize(gray, (320, 240))
        now = time.time()

        if now - last_detection >= 0.4:
            detected = face_cascade.detectMultiScale(
                small_gray,
                scaleFactor=1.2,
                minNeighbors=5,
                minSize=(40, 40)
            )

            new_results = []
            seen_names = set()

            for (sx, sy, sw, sh) in detected:
                x, y, w, h = sx * 2, sy * 2, sw * 2, sh * 2
                face = gray[y:y+h, x:x+w]

                if face.size == 0:
                    continue

                face = cv2.resize(face, (200, 200))
                label, confidence = recognizer.predict(face)

                name = "Unknown"
                color = (0, 0, 255)

                print(
                    "Predicted label:", label,
                    "| Confidence:", round(confidence, 2)
                )

                if confidence < CONFIDENCE_THRESHOLD and label in labels:
                    name = labels[label]
                    seen_names.add(name)
                    recent_predictions[name].append(True)
                    color = (0, 255, 0)

                    matches = len(recent_predictions[name])
                    print(f"{name}: {matches}/{REQUIRED_MATCHES} matching detections")

                    if (
                        matches == REQUIRED_MATCHES
                        and all(recent_predictions[name])
                        and name not in marked_this_run
                    ):
                        print("Confirming attendance for:", name)
                       # success = mark_attendance(name, SESSION_NAME)

                        #if success:
                         #   print(f"SUCCESS: Attendance marked for {name}")
                        #else:
                         #   print(f"INFO: Attendance already exists for {name}.")

                        print(f"TEST ONLY: {name} recognized; attendance NOT saved.")
                        marked_this_run.add(name)

                else:
                    # Do not allow a poor match to count toward confirmation.
                    for student_name in labels.values():
                        recent_predictions[student_name].clear()

                new_results.append(
                    (x, y, w, h, name, color, confidence)
                )

            # If a student was not detected in this cycle, reset their streak.
            for student_name in labels.values():
                if student_name not in seen_names:
                    recent_predictions[student_name].clear()

            results = new_results
            last_detection = now

        for (x, y, w, h, name, color, confidence) in results:
            cv2.rectangle(frame, (x, y), (x+w, y+h), color, 2)
            cv2.putText(
                frame,
                f"{name} ({confidence:.1f})",
                (x, max(y-10, 25)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                color,
                2
            )

        cv2.imshow(window_name, frame)

        if cv2.waitKey(1) & 0xFF == ord("q"):
            break

finally:
    camera.release()
    cv2.destroyAllWindows()

print("Face recognition stopped.")
