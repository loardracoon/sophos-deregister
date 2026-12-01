"""Azure Functions entry points (Python v2 programming model). Logic lives in sophos_deregister.azure_handler."""
import azure.functions as func

from sophos_deregister import azure_handler

app = func.FunctionApp()


@app.function_name(name="vm_deleted")
@app.event_grid_trigger(arg_name="event")
def vm_deleted(event: func.EventGridEvent) -> None:
    # Event Grid retries are disabled in the subscription; a failure is logged, alerted and dead-lettered.
    azure_handler.handle_event(event.event_type, event.get_json())


@app.function_name(name="reconcile")
@app.timer_trigger(schedule="0 15 4 * * *", arg_name="timer", run_on_startup=False, use_monitor=False)
def reconcile(timer: func.TimerRequest) -> None:
    azure_handler.handle_reconcile()
