import csv
import datetime

data = [
    (datetime.date(2026, 7, 1), 862, {'t1': 855, 't2': 0, 't3': 0, 't4': 0, 'manual': 7}),
    (datetime.date(2026, 7, 2), 1012, {'t1': 1009, 't2': 0, 't3': 0, 't4': 0, 'manual': 3}),
    (datetime.date(2026, 7, 3), 874, {'t1': 874, 't2': 0, 't3': 0, 't4': 0, 'manual': 0}),
    (datetime.date(2026, 7, 6), 1049, {'t1': 1032, 't2': 0, 't3': 0, 't4': 0, 'manual': 17}),
    (datetime.date(2026, 7, 7), 986, {'t1': 971, 't2': 0, 't3': 0, 't4': 0, 'manual': 15}),
    (datetime.date(2026, 7, 8), 988, {'t1': 987, 't2': 0, 't3': 0, 't4': 0, 'manual': 1}),
    (datetime.date(2026, 7, 9), 1014, {'t1': 1006, 't2': 0, 't3': 0, 't4': 0, 'manual': 8}),
    (datetime.date(2026, 7, 10), 912, {'t1': 910, 't2': 0, 't3': 0, 't4': 0, 'manual': 2}),
    (datetime.date(2026, 7, 13), 1108, {'t1': 1099, 't2': 0, 't3': 0, 't4': 0, 'manual': 9}),
    (datetime.date(2026, 7, 14), 938, {'t1': 936, 't2': 0, 't3': 0, 't4': 0, 'manual': 2}),
    (datetime.date(2026, 7, 15), 981, {'t1': 947, 't2': 0, 't3': 0, 't4': 0, 'manual': 34}),
    (datetime.date(2026, 7, 16), 1093, {'t1': 1088, 't2': 0, 't3': 0, 't4': 0, 'manual': 5}),
    (datetime.date(2026, 7, 17), 983, {'t1': 979, 't2': 0, 't3': 0, 't4': 0, 'manual': 4}),
    (datetime.date(2026, 7, 20), 1014, {'t1': 1009, 't2': 0, 't3': 0, 't4': 0, 'manual': 5}),
    (datetime.date(2026, 7, 21), 995, {'t1': 990, 't2': 0, 't3': 0, 't4': 0, 'manual': 5}),
    (datetime.date(2026, 7, 22), 992, {'t1': 985, 't2': 0, 't3': 0, 't4': 0, 'manual': 7}),
    (datetime.date(2026, 7, 23), 985, {'t1': 981, 't2': 0, 't3': 0, 't4': 0, 'manual': 4}),
    (datetime.date(2026, 7, 27), 972, {'t1': 968, 't2': 0, 't3': 0, 't4': 0, 'manual': 4}),
    (datetime.date(2026, 7, 28), 1029, {'t1': 1025, 't2': 0, 't3': 0, 't4': 0, 'manual': 4}),
    (datetime.date(2026, 7, 29), 1066, {'t1': 1066, 't2': 0, 't3': 0, 't4': 0, 'manual': 0})
]

price_per_meal = 10.80

csv_file = '/Users/arnaldomartinez/Documents/Documentos - Mac mini de Arnaldo/ArreguiHub/backend/Metropolitano_Julio_2026.csv'

total_lunches = 0
total_amount = 0.0

with open(csv_file, mode='w', newline='') as f:
    writer = csv.writer(f)
    writer.writerow(['Fecha', 'T1 (Torniquete 1)', 'Carga Manual', 'Total Platos', 'Precio Unitario ($)', 'Monto Total ($)'])
    
    for date_obj, total_sold, struct in data:
        t1 = struct.get('t1', 0)
        manual = struct.get('manual', 0)
        amount = total_sold * price_per_meal
        
        writer.writerow([
            date_obj.strftime('%Y-%m-%d'),
            t1,
            manual,
            total_sold,
            f"{price_per_meal:.2f}",
            f"{amount:.2f}"
        ])
        
        total_lunches += total_sold
        total_amount += amount
        
    writer.writerow([])
    writer.writerow(['TOTALES', '', '', total_lunches, '', f"{total_amount:.2f}"])

print(f"Total lunches: {total_lunches}")
print(f"Total amount: {total_amount:.2f}")
