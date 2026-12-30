
import cv2

camera = cv2.VideoCapture(0, cv2.CAP_DSHOW)

if not camera.isOpened():
    print("Unable to open camera.")
    raise SystemExit

cascade = cv2.CascadeClassifier(
    cv2.data.haarcascades
    + "haarcascade_frontalface_default.xml"
)

cv2.namedWindow("FaceTrack - Multiple Face Test", cv2.WINDOW_NORMAL)
cv2.resizeWindow("FaceTrack - Multiple Face Test", 800, 600)

print("Multiple-face detection test started. Press Q to exit.")

try:
    while True:
        ret, frame = camera.read()

        if not ret:
            print("Unable to read camera frame.")
            break

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        faces = cascade.detectMultiScale(
            gray,
            scaleFactor=1.1,
            minNeighbors=4,
            minSize=(50, 50)
        )

        for (x, y, w, h) in faces:
            cv2.rectangle(
                frame, (x, y), (x + w, y + h), (0, 255, 0), 2
            )

        cv2.putText(
            frame,
            f"Faces detected: {len(faces)}",
            (20, 35),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.8,
            (0, 255, 0),
            2
        )

        cv2.imshow("FaceTrack - Multiple Face Test", frame)

        if cv2.waitKey(1) & 0xFF == ord("q"):
            break

finally:
    camera.release()
    cv2.destroyAllWindows()

print("Test completed.")
