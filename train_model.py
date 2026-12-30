
import cv2
import os
import numpy as np

dataset_path = "dataset"
model_path = "trainer"

faces = []
labels = []
label_names = {}

label_id = 0

if not os.path.exists(dataset_path):
    print("Error: Dataset folder not found.")
    raise SystemExit

for student_name in sorted(os.listdir(dataset_path)):
    student_folder = os.path.join(dataset_path, student_name)

    if not os.path.isdir(student_folder):
        continue

    label_names[label_id] = student_name

    for filename in os.listdir(student_folder):
        if not filename.lower().endswith((".jpg", ".jpeg", ".png")):
            continue

        image_path = os.path.join(student_folder, filename)
        image = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)

        if image is None or image.size == 0:
            continue

        image = cv2.resize(image, (200, 200))
        faces.append(image)
        labels.append(label_id)

    label_id += 1

if len(faces) == 0:
    print("Error: No face images found for training.")
    raise SystemExit

recognizer = cv2.face.LBPHFaceRecognizer_create()
recognizer.train(faces, np.array(labels, dtype=np.int32))

os.makedirs(model_path, exist_ok=True)
recognizer.save(os.path.join(model_path, "face_model.yml"))

with open(
    os.path.join(model_path, "labels.txt"),
    "w",
    encoding="utf-8"
) as file:
    for label, name in label_names.items():
        file.write(f"{label},{name}\n")

print("Model training completed successfully!")
print(f"Total face images used: {len(faces)}")
print("Registered students:", ", ".join(label_names.values()))
