docker run -it --rm -p 5000:5000 ^
  --env-file .env ^
  -v "%CD%\uploads":/app/uploads ^
  -v "%CD%\results":/app/results ^
  -v "%CD%\data":/app/data ^
  -v "%CD%\models":/root/.paddlex ^
  pdf-to-excel:latest

pause