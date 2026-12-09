from django.contrib import admin
from django.urls import include, path

from quiz.views import media

urlpatterns = [
    path('admin/', admin.site.urls),
    # Файли питань мають випадкові імена, тож наперед їх не вгадати; перелік папки вимкнено
    path('media/<path:path>', media),
    path('', include('quiz.urls')),
]
