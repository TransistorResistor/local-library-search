"""Source links, context menus and actions for the desktop application."""
import os
import shutil
import webbrowser
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox

from .source_actions import COPY_LINK, ClipboardLink, load_actions, source_context
from .source_clipboard import copy_to_clipboard


class SourceActionsView:
    def source_links(self,sources,widget=None,prefix='source-',evidence_result=None,heading=True):
        if not sources:return
        widget=widget or self.output
        if heading:widget.insert('end','\n\nSources (hover for title, path and dates):\n')
        displayed=set()
        for source in sources:
            if source['id'] in displayed:continue
            displayed.add(source['id'])
            tag=prefix+str(source['id']);label=f"[{source['id']}] {source['title']}"+(f" · PDF page {source['page']}" if type(source.get('page')) is int else '')
            widget.insert('end',label+'\n',tag);widget.tag_configure(tag,foreground='#145da0',underline=True)
            detail='\n'.join([source['title'],source['locator']]+[f'{k}: {source[k]}' for k in ('added_at','modified_at','published_at') if source.get(k)])
            widget.tag_bind(tag,'<Enter>',lambda e,t=detail,w=widget:(w.configure(cursor='hand2'),self.hint(e,t)))
            widget.tag_bind(tag,'<Leave>',lambda e,w=widget:(w.configure(cursor='xterm'),self.hide_hint()))
            database = self.library_key[0] if self.library_key else None
            widget.tag_bind(tag,'<Button-3>',lambda e,s=dict(source),db=database:self.source_actions_menu(e,s,db))
            widget.tag_bind(tag,'<Button-1>',lambda e,s=dict(source),r=evidence_result:self.inspect_citation(s,r) if r is not None else self.open_link(s))

    def search_source_menu(self, event):
        if not self.result_is_current():
            return
        item=self.hits.get(self.tree.identify_row(event.y))
        if item is None:
            return
        locations=item.get('locations')
        source=dict(locations[0],id=locations[0]['source_id']) if locations else item
        database=self.library_key[0] if self.library_key else None
        return self.source_actions_menu(event,source,database)

    def copy_source_text(self,value):
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self.status.set('Copied to clipboard')

    def source_actions_menu(self, event, source, database):
        self.hide_hint()
        try:
            context = self.source_action_context(source, database)
        except ValueError:
            return
        previous = getattr(self, '_source_action_menu', None)
        if previous is not None:
            previous.destroy()
        menu = self._source_action_menu = tk.Menu(self.root, tearoff=False)
        if context.path or context.url:
            menu.add_command(label='Open original',command=lambda:self.open_link(source))
        if context.clipper_url:
            menu.add_command(label='Open in clipper',command=lambda:webbrowser.open(context.clipper_url))
        if context.has_pdf:
            self.add_pdf_actions(menu, context)
        if context.path is not None:
            menu.add_command(label='Open containing folder',command=lambda:self.open_source_folder(context.path))
            menu.add_command(label='Copy file path',command=lambda:self.copy_source_text(str(context.path)))
        menu.add_command(label='View metadata',command=lambda:self.show_source_metadata(source,database))
        menu.add_separator()
        actions = [COPY_LINK] if context.share_url else []
        filename = self.raw.get('source_actions_file')
        if filename:
            try:
                actions.extend(load_actions(self.path.parent / filename))
            except Exception as exc:
                messagebox.showerror('Source actions', str(exc), parent=self.root)
        for action in actions:
            if context.kind in action.kinds and (not action.requires_pdf or context.has_pdf):
                menu.add_command(
                    label=action.label,
                    command=lambda selected=action: self.run_source_action(selected, source, database),
                )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def source_action_context(self, source, database):
        return source_context(source, database, self.raw.get('sources', ()))

    def add_pdf_actions(self, menu, context):
        names = [item.name for item in context.attachments] if context.attachments else [context.path.name]
        for index, name in enumerate(names):
            target = menu
            if len(names) > 1:
                target = tk.Menu(menu, tearoff=False)
                menu.add_cascade(label=name, menu=target)
            attachment = context.attachments[index] if context.attachments else None
            if attachment and attachment.service_url:
                target.add_command(label='Open PDF',command=lambda item=attachment:
                                   webbrowser.open(f'{item.service_url}/asset/{item.sha256}'))
            target.add_command(label='Save PDF as…',command=lambda i=index,n=name:
                               self.save_source_pdf(context, i, n))
            if os.name == 'nt':
                target.add_command(label='Attach PDF to Outlook draft',command=lambda i=index:
                                   self.draft_source_email(context, i))

    def save_source_pdf(self, context, index, name):
        destination = filedialog.asksaveasfilename(parent=self.root, initialfile=name,
                                                   defaultextension='.pdf', filetypes=[('PDF','*.pdf')])
        if destination:
            def save():
                with context.pdf_path(index) as pdf:
                    shutil.copyfile(pdf, destination)
                return Path(destination).name
            self.submit(save, lambda filename:self.status.set(f'Saved {filename}'))

    def draft_source_email(self, context, index):
        try:
            from win32com.client import Dispatch
        except ImportError:
            messagebox.showerror('Outlook draft', 'Install pywin32 in the application environment to use classic Outlook drafts.', parent=self.root)
            return

        def draft():
            import pythoncom
            pythoncom.CoInitialize()
            try:
                with context.pdf_path(index) as pdf:
                    mail = Dispatch('Outlook.Application').CreateItem(0)
                    mail.Subject = context.title
                    mail.Attachments.Add(str(pdf), 1)
                    mail.Display()
            finally:
                pythoncom.CoUninitialize()
        self.submit(draft, lambda _:self.status.set('Opened Outlook draft'))

    def open_source_folder(self,path):
        try:
            os.startfile(str(path.parent))
        except OSError as error:
            messagebox.showerror('Open containing folder',str(error),parent=self.root)

    def show_source_metadata(self,source,database):
        try:
            context=self.source_action_context(source,database)
            self.display_report({'metadata':context.metadata,'field_origins':context.metadata_origins})
        except Exception as error:
            messagebox.showerror('Source metadata',str(error),parent=self.root)

    def run_source_action(self, action, source, database):
        try:
            context = self.source_action_context(source, database)
            result = action.callback(context)
            if isinstance(result, ClipboardLink):
                copy_to_clipboard(self.root, result)
                self.status.set('Source link copied')
            elif isinstance(result, str):
                self.status.set(result)
        except Exception as exc:
            messagebox.showerror(action.label, str(exc), parent=self.root)

    def inspect_citation(self,source,result):
        from .evidence_viewer import show
        show(self,source,result)
