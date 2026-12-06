# Momentum WhatsApp · servicio de prueba

Backend aislado para probar el flujo de confirmación de una bolsa ficticia por WhatsApp.

Requiere Python 3.12 o superior. Para ejecutar la suite local:

```sh
python3 -m unittest discover -s tests -v
```

La configuración de Render inicia el servicio en modo de prueba. Vinculá las credenciales con el gestor del entorno y limitá los destinatarios a los participantes de prueba. La base de la instancia gratuita es descartable.
