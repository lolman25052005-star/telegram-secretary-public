"""Connect one of the secretary's two optional Sent folders without putting a secret in a command."""
import argparse
import base64
from getpass import getpass
import json
from pathlib import Path
import re
import shlex
import subprocess


def provision(ssh, kind=None, address=None, secret=None):
    # Resolve the immutable running image. The production bot only has a read-only bind;
    # this separate non-root process receives a writable bind to its own secret directory.
    probe=subprocess.run([*ssh,'docker inspect -f "{{.Image}}" secretary-staging-bot-1'],
                         capture_output=True,timeout=20,check=False)
    image=probe.stdout.decode('ascii',errors='ignore').strip()
    if probe.returncode or not re.fullmatch('sha256:[0-9a-f]{64}',image):
        raise ValueError('Не удалось связаться с сервером секретаря. Проверь подключение и попробуй ещё раз.')
    args_remote=['docker','run','--rm','-i','--read-only','--cap-drop=ALL',
                 '--security-opt=no-new-privileges','--user','10001:10001','--mount']
    prefix=(shlex.join(args_remote)+' "type=bind,source=$HOME/.config/secretary-staging/teacher-sent,target=/run/teacher-sent" '+
            shlex.join(['--entrypoint','python',image,'-I','-B','-c'])+' ')
    if kind is None:
        check="import os,stat; s=os.stat('/run/teacher-sent'); assert s.st_uid==os.geteuid() and stat.S_IMODE(s.st_mode)==0o700 and os.access('/run/teacher-sent',os.W_OK)"
        result=subprocess.run([*ssh,prefix+shlex.quote(check)],capture_output=True,timeout=20)
        if result.returncode:raise ValueError('Папка настроек исходящей почты недоступна.')
        return
    # Use the checked-out provisioner even if the active bot image predates this
    # feature. Its source and the credential JSON travel separately on stdin.
    module=Path(__file__).resolve().parents[1]/'teacher_sent.py'
    transport="import base64,sys;exec(compile(base64.b64decode(sys.stdin.buffer.readline().strip(),validate=True),'teacher_sent.py','exec'))"
    cmd=prefix+shlex.join([transport,kind])
    payload=base64.b64encode(module.read_bytes())+b'\n'+json.dumps(dict(address=address,password=secret)).encode()
    try:
        result=subprocess.run([*ssh,cmd],input=payload,capture_output=True,timeout=35,check=False)
    except subprocess.TimeoutExpired:
        raise ValueError('Сервер не ответил вовремя. Проверь подключение и повтори попытку.') from None
    if result.returncode:
        raise ValueError('Проверка не прошла. Проверь адрес, пароль приложения и доступ по IMAP в настройках ящика.')


def open_window(ssh, university_address=''):
    from queue import Empty, Queue
    from threading import Thread
    import tkinter as tk
    from tkinter import ttk
    import webbrowser

    window = tk.Tk()
    window.title('Почта секретаря')
    window.resizable(False, False)
    form = ttk.Frame(window, padding=24)
    form.grid(sticky='nsew')
    ttk.Label(form, text='Подключить отправленные письма',
              font=('Segoe UI', 15, 'bold')).grid(row=0, sticky='w', columnspan=2)
    ttk.Label(form, text='Секретарь проверит, писали ли вы преподавателю по вопросу студента.',
              wraplength=400).grid(row=1, sticky='w', columnspan=2, pady=(6, 16))
    choices = ('Университетская почта', 'Яндекс Почта')
    ttk.Label(form, text='Ящик').grid(row=2, sticky='w')
    picker = ttk.Combobox(form, state='readonly', values=choices)
    picker.current(0)
    picker.grid(row=3, sticky='ew', columnspan=2, pady=(2, 10))
    ttk.Label(form, text='Адрес почты').grid(row=4, sticky='w')
    address = ttk.Entry(form, width=47)
    address.grid(row=5, sticky='ew', columnspan=2, pady=(2, 10))
    ttk.Label(form, text='Пароль приложения для IMAP').grid(row=6, sticky='w')
    password = ttk.Entry(form, show='●')
    password.grid(row=7, sticky='ew', pady=(2, 10), padx=(0, 8))
    status = tk.StringVar()
    status_label = ttk.Label(form, textvariable=status, wraplength=400)
    status_label.grid(row=8, sticky='w', columnspan=2)
    done = Queue()

    def paste_password(event=None):
        if password.instate(('disabled',)):
            return 'break'
        try:
            value = window.clipboard_get().strip()
        except tk.TclError:
            value = ''
        if not value or len(value)>256 or any(ord(c)<32 for c in value):
            status.set('В буфере нет пароля. Нажми «Скопировать» рядом с паролем на сайте почты или введи его вручную.')
            return 'break'
        password.delete(0, 'end')
        password.insert(0, value)
        password.focus_set()
        status.set('Пароль вставлен. Нажми «Проверить и подключить».')
        return 'break'

    paste = ttk.Button(form, text='Вставить пароль', command=paste_password)
    paste.grid(row=7, column=1, sticky='ew', pady=(2, 10))
    password.bind('<Shift-Insert>', paste_password)
    password.bind('<<Paste>>', paste_password)

    def switch(event=None):
        address.delete(0, 'end')
        if picker.current() == 0:
            address.insert(0, university_address)
        password.delete(0, 'end')
        status.set('')
        status_label.configure(foreground='')
        (password if address.get() else address).focus_set()

    def collect():
        try:
            ok, message = done.get_nowait()
        except Empty:
            window.after(120, collect)
            return
        picker.configure(state='readonly')
        for widget in (address, password, paste, submit):
            widget.configure(state='normal')
        status.set(message)
        status_label.configure(foreground='#116035' if ok else '#962f23')
        if not ok:
            password.focus_set()

    def submit_form(event=None):
        if submit.instate(('disabled',)):
            return
        target = 'university' if picker.current() == 0 else 'yandex'
        mail, key = address.get().strip(), password.get()
        if '@' not in mail or not key:
            status.set('Укажи полный адрес и пароль приложения.')
            return
        label = picker.get()
        password.delete(0, 'end')
        for widget in (picker, address, password, paste, submit):
            widget.configure(state='disabled')
        status_label.configure(foreground='')
        status.set('Подключаюсь к серверу и проверяю папку «Отправленные»…')

        def check():
            try:
                provision(ssh, target, mail, key)
                done.put((True, label + ' подключена. Сервер открыл «Отправленные». Можно выбрать второй ящик.'))
            except ValueError as error:
                done.put((False, str(error)))
            except (OSError, subprocess.SubprocessError):
                done.put((False, 'Не удалось связаться с сервером секретаря. Повтори попытку.'))

        Thread(target=check, daemon=True).start()
        window.after(120, collect)

    submit = ttk.Button(form, text='Проверить и подключить', command=submit_form)
    submit.grid(row=9, sticky='w', pady=(12, 0))
    ttk.Button(form, text='Закрыть', command=window.destroy).grid(row=9, column=1, sticky='e', pady=(12, 0))
    def guide():
        webbrowser.open(('https://help.mail.ru/mail/login/mailer/',
                         'https://yandex.ru/support/yandex-360/customers/mail/ru/mail-clients/others.html')[picker.current()])

    def password_page():
        webbrowser.open(('https://account.mail.ru/user/2-step-auth/passwords/',
                         'https://id.yandex.ru/security/app-passwords')[picker.current()])

    ttk.Button(form, text='Где включить IMAP?', command=guide).grid(row=10, sticky='w', pady=(12, 0))
    ttk.Button(form, text='Создать пароль приложения', command=password_page).grid(row=10, column=1, sticky='e', pady=(12, 0))
    picker.bind('<<ComboboxSelected>>', switch)
    window.bind('<Return>', submit_form)
    switch()
    window.mainloop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--ssh-config', type=Path, required=True)
    parser.add_argument('--host', default='secretary-target-140')
    parser.add_argument('--account', choices=['university','yandex'])
    parser.add_argument('--university-address', default='', help='Optional prefilled address in the local form.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--gui', action='store_true')
    args = parser.parse_args()
    if not args.ssh_config.is_file() or not re.fullmatch('[A-Za-z][A-Za-z0-9-]{0,95}', args.host):
        parser.error('Проверь путь к файлу SSH и имя сервера.')
    ssh=['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-F',str(args.ssh_config),args.host]
    if args.gui:
        open_window(ssh, args.university_address)
        return
    try:
        if args.check:
            provision(ssh)
            print('Сервер готов принять настройки почты.')
            return
        kind = args.account
        if not kind:
            choice=input('Какую почту подключить? 1 — университетскую, 2 — Яндекс: ').strip()
            if choice not in ('1','2'):
                raise SystemExit('Выбери 1 или 2.')
            kind={'1':'university','2':'yandex'}[choice]
        address=input('Полный адрес ящика: ').strip()
        secret=getpass('Пароль приложения для почты (ввод скрыт): ')
        provision(ssh, kind, address, secret)
        print('Подключено. Сервер подтвердил доступ к папке отправленных писем.')
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error) if isinstance(error, ValueError) else 'Не удалось связаться с сервером секретаря.') from None


if __name__=='__main__':
    main()
