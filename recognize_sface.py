
import cv2
import numpy as np
import pickle
import os
from collections import deque, Counter

MODEL_DIR = "models"

YUNET_PATH = os.path.join(
    MODEL_DIR, "face_detection_yunet_2023mar.onnx"
)
SFACE_PATH = os.path.join(
    MODEL_DIR, "face_recognition_sface_2021dec.onnx"
)
EMBEDDINGS_PATH = os.path.join(
    MODEL_DIR, "sface_embeddings.pkl"
)

SIMILARITY_THRESHOLD = 0.65
MIN_SIMILARITY_MARGIN = 0.08
REQUIRED_MATCHES = 5

with open(EMBEDDINGS_PATH, "rb") as file:
    student_embeddings = pickle.load(file)

student_templates = {}

for name, vectors in student_embeddings.items():
    vectors = np.asarray(vectors, dtype=np.float32)
    mean_vector = vectors.mean(axis=0)
    norm = np.linalg.norm(mean_vector)

    if norm > 0:
        student_templates[name] = mean_vector / norm

if not student_templates:
    print("Error: No valid student embeddings found.")
    raise SystemExit

detector = cv2.FaceDetectorYN_create(
    YUNET_PATH, "", (320, 320), 0.8, 0.3, 5000
)
recognizer = cv2.FaceRecognizerSF_create(SFACE_PATH, "")

camera = cv2.VideoCapture(0, cv2.CAP_DSHOW)

if not camera.isOpened():
    print("Error: Cannot open camera.")
    raise SystemExit

face_histories = {}
next_face_id = 0
MAX_TRACK_DISTANCE = 120

print("FaceTrack multi-face SFace test started. Press Q to quit.")
print("TEST ONLY: attendance will NOT be saved.")

try:
    while True:
        success, frame = camera.read()

        if not success:
            print("Unable to read camera frame.")
            break

        height, width = frame.shape[:2]
        detector.setInputSize((width, height))
        _, faces = detector.detect(frame)

        if faces is None:
            faces = []

        used_track_ids = set()

        for face in faces:
            x, y, w, h = map(int, face[:4])
            center_x = x + w // 2
            center_y = y + h // 2

            best_id = None
            best_distance = MAX_TRACK_DISTANCE

            for track_id, old_track in face_histories.items():
                if track_id in used_track_ids:
                    continue

                old_x, old_y = old_track["center"]
                distance = (
                    (center_x - old_x) ** 2
                    + (center_y - old_y) ** 2
                ) ** 0.5

                if distance < best_distance:
                    best_distance = distance
                    best_id = track_id

            if best_id is None:
                best_id = next_face_id
                next_face_id += 1
                face_histories[best_id] = {
                    "center": (center_x, center_y),
                    "history": deque(maxlen=REQUIRED_MATCHES),
                    "name": None
                }

            used_track_ids.add(best_id)
            track = face_histories[best_id]
            track["center"] = (center_x, center_y)

            aligned = recognizer.alignCrop(frame, face)
            feature = recognizer.feature(aligned).flatten().astype(
                np.float32
            )

            norm = np.linalg.norm(feature)
            if norm <= 0:
                track["history"].clear()
                track["name"] = None
                continue

            feature /= norm

            scores = {
                name: float(np.dot(feature, template))
                for name, template in student_templates.items()
            }

            ranked = sorted(
                scores.items(),
                key=lambda item: item[1],
                reverse=True
            )

            best_name, best_score = ranked[0]
            second_score = ranked[1][1] if len(ranked) > 1 else -1.0
            margin = best_score - second_score

            confident_match = (
                best_score >= SIMILARITY_THRESHOLD
                and margin >= MIN_SIMILARITY_MARGIN
            )

            if confident_match:
                track["history"].append(best_name)
            else:
                track["history"].clear()
                track["name"] = None

            stable_name = None

            if len(track["history"]) == REQUIRED_MATCHES:
                counts = Counter(track["history"])
                candidate, count = counts.most_common(1)[0]

                if count == REQUIRED_MATCHES:
                    stable_name = candidate
                    track["name"] = candidate

            x2, y2 = x + w, y + h

            if stable_name:
                label = f"{stable_name} ({best_score:.2f})"
                color = (0, 255, 0)
                print(
                    f"Stable test match: {stable_name} "
                    f"(similarity {best_score:.3f}, "
                    f"margin {margin:.3f})"
                )
            elif track["name"]:
                label = f"Checking: {track['name']}"
                color = (0, 255, 255)
            else:
                label = "Unknown / Checking"
                color = (0, 165, 255)

            cv2.rectangle(frame, (x, y), (x2, y2), color, 2)
            cv2.putText(
                frame, label, (x, max(25, y - 10)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2
            )

        for track_id in list(face_histories.keys()):
            if track_id not in used_track_ids:
                del face_histories[track_id]

        if len(faces) == 0:
            cv2.putText(
                frame, "No face detected", (20, 35),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 2
            )

        cv2.putText(
            frame, f"Faces detected: {len(faces)} | TEST ONLY",
            (20, height - 20), cv2.FONT_HERSHEY_SIMPLEX,
            0.65, (255, 255, 255), 2
        )

        cv2.imshow("FaceTrack Multi-Face SFace Test", frame)

        if cv2.waitKey(1) & 0xFF == ord("q"):
            break

finally:
    camera.release()
    cv2.destroyAllWindows()

print("Multi-face SFace test stopped. Attendance was not saved.")
